"""Host-side staging for the existing Memories 11 Portainer service."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.stage_immich import CONTROLLER, docker, filtered_archive, read_json, version
from scripts.stage_immich import newer_runtime, media_label, verify_runtime
from delivery import IMAGE_ID, verify_release_image

CACHE = ROOT / ".memories-stage"
TAG = "local/memories-rkmpp:verified"
ENGINE = "memories-rkmpp"
HELPER = "memories_rkmpp_v11"
BUNDLE = "memories-helper.tar.gz"
DONE = ("built", "publication-pending")
LABEL = "org.opencontainers.image.version"
SUITES = {"ffmpeg-tests.log", "core-tests.log", "api-tests.log"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def installed():
    status = json.loads(docker("exec", "nextcloud", "occ", "status", "--output=json"))
    require(status["installed"] and not status["maintenance"] and
            not status["needsDbUpgrade"], "Nextcloud unavailable for staging")
    apps = json.loads(docker("exec", "nextcloud", "occ", "app:list", "--output=json"))["enabled"]
    major = int(status["version"].split(".")[0])
    require(version(apps["memories"])[0] == 11, "Unexpected Memories major version")
    version(apps[HELPER])
    return apps["memories"], apps[HELPER], major


def job_for(state, target):
    version(target)
    entry = state.get("memories:" + target, {})
    if entry.get("status") not in DONE:
        return None
    job = entry["job"]
    require(re.fullmatch("/workspace/jobs/memories-" + re.escape(target) +
                         "-[0-9a-f]{8}", job), "Unexpected job path")
    return job


def check_result(job, result):
    target = job.split("-")[-2]
    hw = result["hardware_qualification"]
    suites = hw["suites"]
    expected = "local/memories-rkmpp:candidate-" + target + "-" + job[-8:]
    require(result["project"] == "memories" and result["job"] == job and
            result["target"] == target and result["image"] == expected and
            result["status"] in DONE and result["finished_at"] and
            IMAGE_ID.fullmatch(result["image_id"]), "Inconsistent Memories job")
    require(hw["ok"] is True and hw["failed"] == 0 and set(suites) == SUITES and
            all(type(n) is int and n > 0 for n in suites.values()) and
            hw["passed"] == sum(suites.values()) and
            re.fullmatch("[a-f0-9]{64}", hw["go_vod_sha256"]), "Missing device tests")
    return expected


def bundle(path, digest, major):
    require(not path.is_symlink() and path.stat().st_size <= 16_000_000 and
            hashlib.sha256(path.read_bytes()).hexdigest() == digest, "Helper checksum mismatch")
    files = {}
    total = 0
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            parts = member.name.split("/")
            require(parts[0] == HELPER and len(parts) <= 10 and
                    all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", p) for p in parts),
                    "Unsafe helper path")
            if member.isdir():
                continue
            name = "/".join(parts[1:])
            total += member.size
            require(name and member.isfile() and name not in files and len(files) < 512 and
                    total <= 32_000_000, "Unsafe helper archive")
            files[name] = archive.extractfile(member).read()
    info = ET.fromstring(files["appinfo/info.xml"])
    deps = info.find("dependencies/nextcloud")
    require(info.findtext("id") == HELPER and files["js/player.js"] and
            int(deps.attrib["min-version"]) <= major <= int(deps.attrib["max-version"]),
            "Wrong helper or unsupported Nextcloud")
    return files, version(info.findtext("version"))


def image(ref):
    obj = json.loads(docker("image", "inspect", ref))[0]
    label = obj["Config"]["Labels"][LABEL]
    match = re.fullmatch(r"memories-(\d+\.\d+\.\d+)-govod-[\w.-]+", label)
    require(match and obj["Architecture"] == "arm64", "Invalid engine image")
    return obj["Id"], version(match[1])


def exists(ref):
    return bool(docker("image", "ls", "--quiet", ref).strip())


def live():
    obj = json.loads(docker("container", "inspect", ENGINE))[0]
    require(obj["State"]["Health"]["Status"] == "healthy" and
            obj["Config"]["Labels"]["com.docker.compose.project"] == "nextcloud_stack",
            "Wrong or unhealthy Memories service")
    return obj["Image"], obj["Config"]["Image"], obj["Id"]


def check_tags(result, current):
    expected = result["image_id"], version(result["target"])
    for ref in (current[0], TAG, result["image"]):
        if ref != current[0] and not exists(ref):
            continue
        observed = image(ref)
        require(observed == expected or (ref != result["image"] and (
                observed[1] < expected[1] or (observed[1] == expected[1] and
                result.get("dependency_refresh") and newer_runtime(result, media_label(ref))))),
                "Refusing downgrade or conflicting same-version image")
    return expected


def prepare(job, result, folder, nc):
    expected = check_tags(result, live())
    with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
        tmp = Path(tmp)
        for name in (BUNDLE, "image.tar.sha256", "image.tar"):
            with (tmp / name).open("xb") as out:
                docker("exec", CONTROLLER, "cat", job + "/" + name, output=out)
        delivery = verify_release_image(tmp, result)
        delivery.update(archive=job + "/image.tar", helper=job + "/" + BUNDLE)
        require(delivery == result["delivery"], "Changed delivery metadata")
        _, helper_version = bundle(tmp / BUNDLE, result["helper_sha256"], nc[2])
        require(helper_version >= version(nc[1]), "Refusing helper downgrade")
        if not exists(result["image"]):
            with tempfile.TemporaryFile(dir=tmp) as stream:
                filtered_archive(tmp / "image.tar", stream)
                stream.seek(0)
                subprocess.run(["docker", "image", "load", "--quiet"], stdin=stream,
                               check=True, timeout=600)
        require(image(result["image_id"]) == expected, "Unexpected imported image")
        verify_runtime(result)
        require(installed() == nc and job_for(read_json("/workspace/state.json"), nc[0]) == job
                and read_json(job + "/result.json") == result, "Job or installation changed")
        check_tags(result, live())
        folder.mkdir(mode=0o700, exist_ok=True)
        (tmp / "result.json").write_text(json.dumps(result))
        for name in (BUNDLE, "result.json"):
            (tmp / name).replace(folder / name)
        docker("image", "tag", expected[0], result["image"])
        docker("image", "tag", expected[0], TAG)
        require(image(TAG) == expected, "Verified tag mismatch")
        print(f"Staged {result['image']} and matching helper at {folder}")


def stage():
    os.umask(0o077)
    CACHE.mkdir(mode=0o700, exist_ok=True)
    require(not CACHE.is_symlink() and CACHE.stat().st_uid == os.getuid() and
            CACHE.stat().st_mode & 0o077 == 0, "Insecure staging directory")
    nc = installed()
    job = job_for(read_json("/workspace/state.json"), nc[0])
    if not job:
        return
    folder = CACHE / Path(job).name
    result = read_json(job + "/result.json")
    check_result(job, result)
    require(not folder.is_symlink(), "Unexpected staging symlink")
    saved = folder / "result.json"
    if (not saved.exists() or json.loads(saved.read_text()) != result or
            not exists(TAG) or image(TAG)[0] != result["image_id"]):
        prepare(job, result, folder, nc)
    files, helper_version = bundle(folder / BUNDLE, result["helper_sha256"], nc[2])
    require(helper_version >= version(nc[1]), "Refusing helper downgrade")
    current = live()
    if current[:2] != (result["image_id"], TAG):
        return
    receipt = folder / "applied.json"
    if receipt.exists() and json.loads(receipt.read_text()).get("container") == current[2]:
        return
    synchronize(folder, result, files, helper_version, nc, current)


APP = Path("/armbian/nextcloud/config/www/nextcloud/apps") / HELPER
OPT_IN = "cc.memories-rkmpp.sync-helper"


def live_files(path):
    require(path.is_dir() and not path.is_symlink(), "Invalid helper directory")
    files = {}
    for p in path.rglob("*"):
        require(not p.is_symlink() and (p.is_dir() or p.is_file()), "Unsafe helper entry")
        if p.is_file():
            files[p.relative_to(path).as_posix()] = p.read_bytes()
    return files


def handshake():
    # Use Nextcloud's own go-vod protocol and reachability check.
    return json.loads(php(r'echo json_encode(\OC::$server->get('
                          r'\OCA\Memories\Service\BinExt::class)->testGoVod("memories-rkmpp:47788"));'))["version"]


def php(code):
    return docker("exec", "-u", "abc", "nextcloud", "php", "-r",
                  'define("OC_CONSOLE", true); require "/app/www/public/lib/base.php"; ' + code)


def exchange(a, b):
    # Both directories reside on the same filesystem on the Radxa.
    import ctypes
    swap = ctypes.CDLL(None, use_errno=True).renameat2
    if swap(-100, os.fsencode(a), -100, os.fsencode(b), 2) != 0:
        raise OSError(ctypes.get_errno(), "Atomic helper exchange failed")


def refresh():
    php(r'$c=\OC::$server->get(\OCP\IConfig::class);'
        r'$c->setAppValue("theming","cachebuster",(string)((int)$c->getAppValue("theming","cachebuster","0")+1));')


def synchronize(folder, result, files, helper_version, nc, current):
    require(current[:2] == (result["image_id"], TAG) and live() == current,
            "The verified engine is not active")
    import io
    with tarfile.open(fileobj=io.BytesIO(docker("cp", ENGINE + ":/app/go-vod", "-"))) as tar:
        binary = tar.getmember("go-vod")
        require(binary.isfile() and hashlib.file_digest(tar.extractfile(binary), "sha256").hexdigest()
                == result["hardware_qualification"]["go_vod_sha256"], "Running go-vod changed")
    original = live_files(APP)
    require(ET.fromstring(original["appinfo/info.xml"]).findtext("version") == nc[1],
            "Installed helper version differs from Nextcloud")
    protocol = handshake()
    if original != files:
        labels = json.loads(docker("inspect", "--format", "{{json .Config.Labels}}", current[2]))
        require(labels.get(OPT_IN) == "true", "Helper staged. Portainer opt-in required")
        require(helper_version >= version(nc[1]), "Refusing helper downgrade")
        require(set(files) == set(original) and not any(
            "/migration/" in name.lower() or "database.xml" in name.lower() for name in files),
            "Helper layout changed or contains migrations. Manual review required")
        require(not (folder / "sync-pending").exists(), "Inspect previous helper failure")
        require(APP.resolve() == APP and APP.stat().st_uid == os.getuid() and
                APP.stat().st_dev == folder.stat().st_dev, "Unexpected helper mount")
        # On success the exchange leaves the exact old directory in this private backup.
        backup = Path(tempfile.mkdtemp(prefix="previous-", dir=folder))
        for name, data in files.items():
            dest = backup / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        require(live_files(backup) == files and live_files(APP) == original and
                live() == current and installed() == nc, "Installation changed during staging")
        pending = folder / "sync-pending"
        pending.write_text(str(backup))
        exchange(backup, APP)
        try:
            if helper_version != version(nc[1]):
                php(r'if (!\OC_App::updateApp("memories_rkmpp_v11")) { exit(1); }')
            refresh()
            require(installed() == (nc[0], ".".join(map(str, helper_version)), nc[2]) and
                    live_files(APP) == files and live() == current and handshake() == protocol,
                    "Post-install check failed")
        except Exception:
            exchange(backup, APP)
            # Restore only this helper's version marker. No database migrations allowed.
            if helper_version != version(nc[1]):
                docker("exec", "nextcloud", "occ", "config:app:set", HELPER, "installed_version",
                       "--value=" + nc[1])
            refresh()
            raise
        pending.unlink()
        print(f"Installed matching helper. Backup: {backup}")
    receipt = folder / "applied.json"
    receipt.with_suffix(".tmp").write_text(json.dumps({"container": current[2],
        "image_id": current[0], "protocol": protocol, "helper_sha256": result["helper_sha256"]}))
    receipt.with_suffix(".tmp").replace(receipt)
    print("Live Memories engine and helper match. Nextcloud handshake passed.")


if __name__ == "__main__":
    stage()
