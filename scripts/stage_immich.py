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


def stage_needed(target):
    live = json.loads(docker("container", "inspect", "immich_server",
                             "--format", "{{json .Config.Labels}}"))
    if target <= version(live[LABEL]):
        return False
    if docker("image", "ls", "--quiet", TAG).strip() and target <= inspect(TAG)[1]:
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


def stage():
    choice = newest(read_json("/workspace/state.json"))
    if not choice or not stage_needed(choice[0]):
        return
    target, job = choice
    result = read_json(job + "/result.json")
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
    if (newest(read_json("/workspace/state.json")) != choice or
            read_json(job + "/result.json") != result or not stage_needed(target)):
        raise ValueError("Job or active version changed during import")
    candidate = result["image"]
    if docker("image", "ls", "--quiet", candidate).strip() and inspect(candidate)[0] != image_id:
        raise ValueError("Refusing to overwrite an existing candidate")
    docker("image", "tag", image_id, candidate)
    docker("image", "tag", image_id, TAG)
    if inspect(TAG) != (image_id, target):
        raise ValueError("Could not verify staged tag")
    print(f"Staged {candidate} as {TAG} ({image_id}). No services restarted.")


if __name__ == "__main__":
    stage()
