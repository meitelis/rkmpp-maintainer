"""Opt-in host job for Portainer. Import and tag only. Never run a candidate."""
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from delivery import IMAGE_ID, verify_release_image

CONTROLLER = "rkmpp-maintainer-maintainer-1"
TAG = "local/immich-rkmpp:verified"
SERVER = "local/immich-rkmpp:ready"
ML = "local/immich-ml-rknn:ready"
ML_REPO = "ghcr.io/immich-app/immich-machine-learning"
REVISION = "cc.immich-rkmpp.upstream-revision"
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
LABEL = "cc.immich-rkmpp.upstream-version"


def version(value):
    if not re.fullmatch(VERSION, value):
        raise ValueError("Invalid Immich version")
    return tuple(map(int, value.split(".")))


def docker(*args, output=subprocess.PIPE):
    return subprocess.run(["docker", *args], stdout=output, check=True, timeout=600).stdout


def read_json(path):
    return json.loads(docker("exec", CONTROLLER, "cat", path))


def newest(state):
    releases = []
    for key, entry in state.items():
        if not re.fullmatch("immich:" + VERSION, key):
            continue
        if entry.get("status") not in ("built", "publication-pending"):
            continue
        target = key.split(":")[1]
        job = entry["job"]
        if not re.fullmatch("/workspace/jobs/immich-" + re.escape(target) + "-[0-9a-f]{8}", job):
            raise ValueError("Unexpected job path")
        releases.append((version(target), job))
    return max(releases, default=None)


def check_result(job, result):
    target = job.split("-")[-2]
    expected = "local/immich-rkmpp:candidate-" + target + "-" + job[-8:]
    hw = result.get("hardware_qualification", {})
    if (result.get("project") != "immich" or result.get("job") != job or
            result.get("target") != target or result.get("image") != expected or
            result.get("status") not in ("built", "publication-pending") or
            not result.get("finished_at") or not IMAGE_ID.fullmatch(result.get("image_id", "")) or
            hw.get("failed") != 0 or hw.get("passed") != hw.get("required_cases") or
            hw.get("passed", 0) < 38):
        raise ValueError("Incomplete or inconsistent Immich result")


def inspect(ref):
    image = json.loads(docker("image", "inspect", ref))[0]
    return image["Id"], version(image["Config"]["Labels"][LABEL])


MEDIA_LABEL = "cc.rkmpp.jellyfin-ffmpeg"


def media_version(tag):
    match = re.fullmatch(r"8\.(\d+)\.(\d+)-([1-9]\d*)", tag)
    if not match:
        raise ValueError("Invalid FFmpeg revision")
    return tuple(map(int, match.groups()))


def media_label(ref):
    labels = json.loads(docker("image", "inspect", ref, "--format", "{{json .Config.Labels}}"))
    return labels.get(MEDIA_LABEL, "")


def checked_media(result):
    verified = result["media_verified"]
    tag = verified["version"]
    if (result["media_pin"] != {"version": tag, "digest": verified["digest"]} or
            not re.fullmatch("sha256:[a-f0-9]{64}", verified["digest"]) or
            set(verified["files"]) != {"ffmpeg", "ffprobe", "lib/librockchip_mpp.so.1", "lib/librga.so.2"} or
            not all(re.fullmatch("[a-f0-9]{64}", h) for h in verified["files"].values())):
        raise ValueError("Incomplete FFmpeg qualification")
    return media_version(tag)


def newer_runtime(result, old):
    if not result or not result.get("dependency_refresh"):
        return False
    return checked_media(result) > (media_version(old) if old else ())


def verify_runtime(result):
    if result.get("media_pin") and media_label(result["image_id"]) != result["media_pin"]["version"]:
        raise ValueError("Wrong imported FFmpeg package")


def image_id(ref):
    if not docker("image", "ls", "--quiet", ref).strip():
        return None
    return docker("image", "inspect", ref, "--format", "{{.Id}}").decode().strip()


def image_info(ref):
    image = json.loads(docker("image", "inspect", ref))[0]
    if (image["Os"], image["Architecture"]) != ("linux", "arm64") or not IMAGE_ID.fullmatch(image["Id"]):
        raise ValueError("Expected a Linux ARM64 image")
    return image["Id"], image["Config"]["Labels"]


def check_ml(ref, release, revision):
    identity, labels = image_info(ref)
    if (labels.get("org.opencontainers.image.version") != "v" + release or
            labels.get("org.opencontainers.image.revision") != revision or
            labels.get("org.opencontainers.image.source") != "https://github.com/immich-app/immich"):
        raise ValueError("RKNN image must match the server release and upstream commit")
    return identity


def prepare_pair(server_id, release, upstream):
    identity, labels = image_info(server_id)
    if (identity != server_id or version(release)[0] != 4 or labels.get(LABEL) != release or
            not re.fullmatch("[a-f0-9]{40}", upstream) or labels.get(REVISION) != upstream):
        raise ValueError("Unexpected server identity or upstream revision")
    media_version(labels[MEDIA_LABEL])
    ref = ML_REPO + ":v" + release + "-rknn"
    docker("image", "pull", "--platform", "linux/arm64", ref)
    return server_id, check_ml(ref, release, upstream)


def publish_pair(server_id, ml_id):
    # Docker has no multi-tag transaction. Preserve both old IDs, switch the
    # server last, then read both back. Roll back changes on a failed switch.
    before = {ref: image_id(ref) for ref in (ML, SERVER)}
    desired = {ML: ml_id, SERVER: server_id}
    if before[SERVER] and inspect(before[SERVER])[1] > inspect(server_id)[1]:
        raise ValueError("Refusing to roll the staged server back")
    if before[SERVER] and media_version(media_label(before[SERVER])) > media_version(media_label(server_id)):
        raise ValueError("Refusing to roll the staged FFmpeg package back")
    if before == desired:
        return
    print("Staging Immich pair. Wait for READY before updating the stack.", flush=True)
    changed = []
    try:
        for ref, identity in desired.items():
            if identity == before[ref]:
                continue
            if image_id(ref) != before[ref]:
                raise ValueError("Image tag changed during staging")
            changed.append(ref)
            docker("image", "tag", identity, ref)
        if any(image_id(ref) != identity for ref, identity in desired.items()):
            raise ValueError("Staged pair changed during verification")
    except Exception:
        for ref in reversed(changed):
            if image_id(ref) == desired[ref]:
                if before[ref]:
                    docker("image", "tag", before[ref], ref)
                else:
                    docker("image", "rm", "--no-prune", ref)
        raise
    release = ".".join(map(str, inspect(server_id)[1]))
    print(f"READY Immich {release} {SERVER}={server_id} {ML}={ml_id}. No restart.")


def stage_needed(target, result=None):
    live = json.loads(docker("container", "inspect", "immich_server",
                             "--format", "{{json .Config.Labels}}"))
    running = version(live[LABEL])
    if target < running or (target == running and not newer_runtime(result, live.get(MEDIA_LABEL, ""))):
        return False
    if target[0] != running[0]:
        raise ValueError("Review major-version migration before changing the verified tag")
    tag = SERVER if target[0] == 4 else TAG
    if docker("image", "ls", "--quiet", tag).strip():
        staged = inspect(tag)[1]
        if target < staged or (target == staged and
                               (not result or not newer_runtime(result, media_label(tag)))):
            return False
    return True


def filtered_archive(source, dest):
    # Rebuild a Docker-save stream without tags or alternate OCI indexes.
    # Only the verified config and layer bytes may reach the production daemon.
    with tarfile.open(source, "r:") as saved, tarfile.open(fileobj=dest, mode="w|") as out:
        entries = json.load(saved.extractfile("manifest.json"))
        if len(entries) != 1 or len(entries[0]["RepoTags"]) != 1:
            raise ValueError("Refusing multi-image or multi-tag export")
        entry = entries[0]
        manifest = {"Config": entry["Config"], "Layers": entry["Layers"], "RepoTags": []}
        data = json.dumps([manifest]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(data)
        out.addfile(info, io.BytesIO(data))
        for name in dict.fromkeys([entry["Config"], *entry["Layers"]]):
            if not re.fullmatch(r"blobs/sha256/[a-f0-9]{64}", name):
                raise ValueError("Unexpected archive member")
            member = saved.getmember(name)
            if not member.isfile():
                raise ValueError("Expected regular file")
            info = tarfile.TarInfo(name)
            info.size = member.size
            out.addfile(info, saved.extractfile(member))


def repair_ml():
    """Recreate a missing RKNN alias even if there is no new application job.

    An unused image can be pruned while Portainer is still on the old tag.
    Only repair an existing, versioned v4 server pair. Never move the server.
    """
    server = image_id(SERVER)
    if not server:
        return
    identity, labels = image_info(server)
    release, revision = labels[LABEL], labels[REVISION]
    if version(release)[0] != 4 or identity != server:
        return
    current = image_id(ML)
    if current:
        try:
            check_ml(current, release, revision)
            return
        except ValueError:
            # Interrupted two-tag switch. The server tag is the commit point.
            pass
    print(f"Restoring matching RKNN image for Immich {release}", flush=True)
    pair = prepare_pair(server, release, revision)
    if image_id(SERVER) != server or image_id(ML) != current:
        raise ValueError("Immich tags changed while fetching RKNN")
    publish_pair(*pair)


def stage():
    choice = newest(read_json("/workspace/state.json"))
    if not choice:
        repair_ml()
        return
    target, job = choice
    result = read_json(job + "/result.json")
    if not stage_needed(target, result):
        repair_ml()
        return
    check_result(job, result)
    image_id = result["image_id"]
    # Snapshot files privately on the host. No host socket in the builder.
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        folder = Path(temp)
        for name in ("image.tar.sha256", "image.tar"):
            with (folder / name).open("xb") as stream:
                docker("exec", CONTROLLER, "cat", job + "/" + name, output=stream)
        delivery = verify_release_image(folder, result)
        delivery["archive"] = job + "/image.tar"
        if delivery != result["delivery"]:
            raise ValueError("Delivery metadata changed")
        with tempfile.TemporaryFile(dir=temp) as stream:
            filtered_archive(folder / "image.tar", stream)
            stream.seek(0)
            subprocess.run(["docker", "image", "load", "--quiet"], stdin=stream,
                           check=True, timeout=600)
    if inspect(image_id) != (image_id, target):
        raise ValueError("Imported ID or release label differs")
    verify_runtime(result)
    if target[0] == 4:
        checked_media(result)
        release = read_json(job + "/release.json")
        if release.get("target") != result["target"] or release.get("project") != "immich":
            raise ValueError("Wrong Immich source manifest")
        pair = prepare_pair(image_id, result["target"], release["upstream_commit"])
    if (newest(read_json("/workspace/state.json")) != choice or
            read_json(job + "/result.json") != result or not stage_needed(target, result)):
        raise ValueError("Job or active version changed during import")
    candidate = result["image"]
    if docker("image", "ls", "--quiet", candidate).strip() and inspect(candidate)[0] != image_id:
        raise ValueError("Refusing to overwrite an existing candidate")
    docker("image", "tag", image_id, candidate)
    if target[0] == 4:
        publish_pair(*pair)
        return
    docker("image", "tag", image_id, TAG)
    if inspect(TAG) != (image_id, target):
        raise ValueError("Could not verify staged tag")
    print(f"Staged {candidate} as {TAG} ({image_id}). No services restarted.")


if __name__ == "__main__":
    stage()
