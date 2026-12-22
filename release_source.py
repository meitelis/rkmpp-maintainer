"""Self-contained RKMPP source snapshots. No fork updates, patch stack or publishing."""
import json
import re
import shutil
import time
from pathlib import Path

import media_updates as media
from core import http_json, latest_release, save_json, version
from evidence import candidate_source_digest
from profiles import PROJECTS, current_version, git, reconcile

HERE = Path(__file__).resolve().parent
SEEDS = {"immich": "2fcc8d4ddb18408f3f2e8d29cf5a1735e412e29f",
         "memories": "fe05132c82f7b09859723222a2d3512e6376b470"}
DONE = {"built", "publication-pending"}
_responses = {}


def public(path):
    # Admission retries every 90 seconds. Avoid polling GitHub on each retry.
    now = time.monotonic()
    if path not in _responses or now - _responses[path][0] >= 840:
        _responses[path] = (now, http_json("https://api.github.com/" + path))
    return _responses[path][1]


def latest(project):
    repo = PROJECTS[project]["upstream"]
    item = latest_release(public(f"repos/{repo}/releases?per_page=100"))
    if not item:
        raise ValueError("No stable release")
    return item["tag_name"].removeprefix("v")


def manifest(project, root):
    name = "upstream.json" if project == "immich" else "upstream-version.json"
    return json.loads((root / name).read_text())


def package_seeds():
    """Only invoked at image build time. Fetch immutable Git objects, never fork HEAD."""
    for project, revision in SEEDS.items():
        dest = HERE / "seeds" / project
        dest.mkdir(parents=True)
        git(dest, "init", "-q")
        git(dest, "fetch", "--depth=1", "--no-tags",
            "https://github.com/" + PROJECTS[project]["fork"] + ".git", revision)
        git(dest, "checkout", "--detach", revision)
        if git(dest, "rev-parse", "HEAD") != revision:
            raise RuntimeError("Seed mismatch")
        save_json(dest.parent / (project + ".json"),
                  {"digest": candidate_source_digest(dest), "commit": revision})


def baseline(project, workspace, state):
    seed = HERE / "seeds" / project
    info = json.loads((seed.parent / (project + ".json")).read_text())
    if info["commit"] != SEEDS[project]:
        raise RuntimeError("Unexpected packaged source")
    minimum = version(current_version(project, seed))
    choices = []
    for key, entry in state.items():
        if re.fullmatch(project + r":\d+\.\d+\.\d+", key) and entry["status"] in DONE:
            target = key.split(":")[1]
            if version(target) >= minimum:
                choices.append((version(target), target, entry))
    if not choices:
        return seed, info["digest"]
    _, target, entry = max(choices)
    job = Path(entry["job"])
    if (job.is_symlink() or job.resolve().parent != (workspace / "jobs").resolve()
            or not re.fullmatch(project + "-" + re.escape(target) + "-[0-9a-f]{8}", job.name)):
        raise ValueError("Invalid source location")
    result = json.loads((job / "result.json").read_text())
    hw = result["hardware_qualification"]
    image = result["image_id"]
    root = job / "source"
    if (root.is_symlink() or result["project"] != project or result["target"] != target
            or result["job"] != str(job) or result["status"] not in DONE or not result["finished_at"]
            or result["kind"] != "release-candidate" or result["candidate_verified"] is not True
            or result["agent_review"]["review_complete"] is not True or hw["ok"] is not True
            or not re.fullmatch("sha256:[a-f0-9]{64}", image) or hw["image_id"] != image
            or hw["arch"] != "arm64" or result["delivery"]["image_id"] != image
            or current_version(project, root) != target):
        raise ValueError("Last local source did not qualify")
    return root, result["candidate_source_sha256"]


def plan(project, workspace, state, target, package):
    root, digest = baseline(project, workspace, state)
    if candidate_source_digest(root) != digest:
        raise ValueError("Source checksum changed")
    old = current_version(project, root)
    if version(target) < version(old):
        raise ValueError("Refusing an application downgrade")
    if version(target)[0] != version(old)[0]:
        raise ValueError("Major release requires migration review")
    recipe = (root / media.RECIPES[project]).read_text()
    pins = re.findall(r"ADD --checksum=(sha256:[a-f0-9]{64}) https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v([^/]+)/", recipe)
    if len(pins) != 1:
        raise ValueError("Expected one managed ARM64 package")
    previous, tag = pins[0]
    if media.revision(package["version"]) < media.revision(tag):
        raise ValueError("Refusing a runtime downgrade")
    if package["version"] == tag:
        if package["digest"] != previous:
            raise ValueError("Same package version has a different checksum")
        if old == target:
            return None
    return dict(project=project, source=str(root), digest=digest, old=old,
                target=target, package=package)


def snapshot(source, digest, dest):
    """Materialize reviewed files only. No caches, stale Git config or patch application."""
    dest.mkdir()
    git(dest, "init", "-q")
    for name in git(source, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0"):
        if not name:
            continue
        path = source / name
        if (".git" in Path(name).parts or Path(name).is_absolute() or ".." in Path(name).parts
                or path.is_symlink() or path.resolve() != path.absolute() or not path.is_file()):
            raise ValueError("Unsafe source entry")
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, dest / name)
    git(dest, "add", "-f", "--", ".")
    if candidate_source_digest(dest) != digest:
        raise ValueError("Source changed during copy")
    git(dest, "-c", "user.name=Local builder", "-c", "user.email=builder@localhost",
        "commit", "-qm", "Qualified input")


def prepare(job, request):
    project, old, target = (request[k] for k in ("project", "old", "target"))
    root, upstream = job / "source", job / "upstream"
    snapshot(Path(request["source"]), request["digest"], root)
    upstream.mkdir()
    git(upstream, "init", "-q")
    repo = PROJECTS[project]["upstream"]
    for tag in dict.fromkeys((old, target)):
        git(upstream, "fetch", "--depth=1", "--no-tags", f"https://github.com/{repo}.git",
            f"refs/tags/v{tag}:refs/tags/v{tag}")
    before, after = [git(upstream, "rev-parse", "v" + t + "^{commit}") for t in (old, target)]
    if before != manifest(project, root)["commit"]:
        raise ValueError("Official tag changed since the previous review")
    git(upstream, "checkout", "--detach", after)
    notes, changes = ([], []) if old == target else reconcile(project, root, upstream, old, target, before, after)
    media.pin(root, project, request["package"])
    release = dict(project=project, baseline=old, target=target, upstream_commit=after,
                   previous_commit=before, changes=changes, merge_notes=notes, input_sha256=request["digest"])
    save_json(job / "release.json", release)
    return release


if __name__ == "__main__":
    package_seeds()
