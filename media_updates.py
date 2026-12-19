"""Pin stable Jellyfin ARM64 packages independently of application releases."""
import hashlib
import json
import re
import uuid
from pathlib import Path

from core import command
from evidence import candidate_source_digest
from profiles import current_version, git

LABEL = "cc.rkmpp.jellyfin-ffmpeg"
RECIPES = {"immich": "Dockerfile.rkmpp", "memories": "go-vod/Dockerfile.rkmpp-test"}
START = "# BEGIN managed Jellyfin FFmpeg"
END = "# END managed Jellyfin FFmpeg"


def revision(tag):
    match = re.fullmatch(r"8\.(\d+)\.(\d+)-([1-9]\d*)", tag)
    if not match:
        raise ValueError("Expected reviewed Jellyfin 8.x.y-N release")
    return (8, *map(int, match.groups()))


def asset_url(tag):
    revision(tag)
    return (f"https://github.com/jellyfin/jellyfin-ffmpeg/releases/download/v{tag}/"
            f"jellyfin-ffmpeg8_{tag}-trixie_arm64.deb")


def discover_media(github):
    r = github("repos/jellyfin/jellyfin-ffmpeg/releases/latest")
    if r.get("draft") or r.get("prerelease") or not r["tag_name"].startswith("v"):
        raise ValueError("Expected stable Jellyfin release")
    tag = r["tag_name"][1:]
    url = asset_url(tag)
    matches = [a for a in r["assets"] if a["name"] == url.rsplit("/", 1)[1]
               and a["browser_download_url"] == url]
    if len(matches) != 1 or not re.fullmatch("sha256:[a-f0-9]{64}", matches[0].get("digest") or ""):
        raise ValueError("Missing or ambiguous verified ARM64 package")
    return {"version": tag, "digest": matches[0]["digest"]}


def monitor_drivers(github):
    # The Memories MPP ABI patch cannot be silently replaced by an SDK head.
    observed = {}
    for name, repo in (("mpp", "nyanmisaka/mpp"), ("rga", "airockchip/librga")):
        try:
            observed[name] = github(f"repos/{repo}/commits?per_page=1")[0]["sha"]
        except (OSError, KeyError, IndexError, ValueError, TypeError) as error:
            observed[name] = "unknown:" + type(error).__name__
    return observed


def plan(workspace, record, state, media):
    """Keep the last usable application delivery while a dependency job runs."""
    project, target = record["project"], record["latest"]
    key = project + ":" + target
    entry = state.get(key, {})
    if not media:
        return (key, {}) if record["update"] else None
    if entry.get("status") == "publication-pending":
        return key, {}
    prior = None
    if entry.get("status") == "built":
        folder = Path(entry["job"]).resolve()
        if folder.parent != (workspace / "jobs").resolve():
            raise RuntimeError("Prior job is outside workspace")
        prior = json.loads((folder / "result.json").read_text())
        current = prior.get("media_verified")
        if current:
            if revision(current["version"]) > revision(media["version"]):
                raise RuntimeError("Refusing Jellyfin rollback")
            if current["version"] == media["version"]:
                if current["digest"] != media["digest"]:
                    raise RuntimeError("Jellyfin digest changed for the same version")
                return None
    elif record["update"]:
        return key, {"media": media}
    elif record["current"] != target:
        return None
    else:
        recipe = workspace / "monitor" / project / RECIPES[project]
        if recipe.is_file() and asset_url(media["version"]) in recipe.read_text() and (
                "--checksum=" + media["digest"]) in recipe.read_text():
            return None
    return key + ":ffmpeg:" + media["version"], dict(media=media, refresh=True, prior=prior)


def pin(root, project, media):
    tag, digest = media["version"], media["digest"]
    url = asset_url(tag)
    if not re.fullmatch("sha256:[a-f0-9]{64}", digest):
        raise ValueError("Invalid media checksum")
    path = root / RECIPES[project]
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("Unsafe recipe")
    text = path.read_text()
    stage = "rkmpp" if project == "immich" else "media"
    matches = re.findall(rf"^FROM [^ \n]+ AS {stage}$", text, re.M)
    if len(matches) != 1:
        raise RuntimeError("Missing unique media stage")
    base = matches[0]
    if START in text or END in text:
        if text.count(START) != 1 or text.count(END) != 1:
            raise RuntimeError("Ambiguous media section")
        before, tail = text.split(START)
        block, after = tail.split(END)
        previous = re.findall(r'jellyfin-ffmpeg8_([\d.-]+)-trixie_arm64.deb', block)
        if len(previous) != 1 or base not in block or revision(previous[0]) > revision(tag):
            raise RuntimeError("Refusing malformed or older multimedia revision")
        if previous[0] == tag and "--checksum=" + digest not in block:
            raise RuntimeError("Jellyfin changed a previously pinned release")
        text = before + base + after
    lines = [START, "FROM scratch AS rkmpp_ffdeb",
             f"ADD --checksum={digest} {url} /ff.deb", base]
    if project == "immich":
        lines.append("RUN apt-get -o Dir::Etc::sourcelist=sources.list.d/debian.sources "
                     "-o Dir::Etc::sourceparts=- update && apt-get install -y --no-install-recommends "
                     "libelf1t64 libpciaccess0 && rm -rf /var/lib/apt/lists/* && "
                     "if dpkg -s jellyfin-ffmpeg7 2>/dev/null | grep -q '^Status: install ok installed'; "
                     "then dpkg -r jellyfin-ffmpeg7; fi")
    lines += ["RUN --mount=from=rkmpp_ffdeb,source=/ff.deb,target=/tmp/ff.deb "
              "dpkg -i /tmp/ff.deb && "
              f"dpkg -s jellyfin-ffmpeg8 | grep -Fx 'Version: {tag}-trixie' && "
              "/usr/lib/jellyfin-ffmpeg/ffmpeg -version && /usr/lib/jellyfin-ffmpeg/ffprobe -version", END]
    text = text.replace(base, "\n".join(lines))
    if project == "immich":
        text = text.replace("Reuse matching runtime dependencies, FFmpeg, CLI and core plugins.",
                            "Reuse Immich runtime, CLI and plugins. Pin RKMPP FFmpeg separately.")
    path.write_text(text)
    final = path if project == "immich" else root / "go-vod/Dockerfile.rkmpp"
    if final.is_symlink() or not final.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("Unsafe runtime recipe")
    prefix = "LABEL " + LABEL + "="
    lines = [x for x in final.read_text().splitlines() if not x.startswith(prefix)]
    final.write_text("\n".join(lines) + f'\n{prefix}"{tag}"\n')


def refresh_base(root, project, target, previous):
    """Reuse the exact reviewed candidate when the app PR still awaits owner review."""
    if current_version(project, root) == target:
        return
    if not previous or previous["project"] != project or previous["target"] != target:
        raise RuntimeError("Missing prior application candidate")
    sha = previous.get("commit", "")
    if (previous.get("candidate_verified") is not True or previous.get("status") != "built"
            or not re.fullmatch("[0-9a-f]{40}", sha)
            or git(root, "rev-parse", sha + "^") != git(root, "rev-parse", "HEAD")):
        raise RuntimeError("Application baseline changed. Reconcile before refreshing FFmpeg")
    git(root, "restore", "--source=" + sha, "--worktree", "--", ".")
    if (current_version(project, root) != target or
            candidate_source_digest(root) != previous["candidate_source_sha256"]):
        raise RuntimeError("Previous candidate differs from the reviewed app source")


def inspect_media(tag, project, media, scratch, cleanup):
    """Capture shipped library hashes and compare the smoke and release payloads."""
    def hashes(image):
        name = "rkmpp-maintainer-hash-" + uuid.uuid4().hex[:12]
        dest = scratch / name
        dest.mkdir()
        result = {}
        try:
            command(["docker", "create", "--name", name, "--label",
                     "rkmpp.maintainer.transient=true", image], timeout=60)
            for path in ("ffmpeg", "ffprobe", "lib/librockchip_mpp.so.1", "lib/librga.so.2"):
                output = dest / Path(path).name
                command(["docker", "cp", "-L", name + ":/usr/lib/jellyfin-ffmpeg/" + path,
                         str(output)], timeout=120)
                with output.open("rb") as stream:
                    result[path] = hashlib.file_digest(stream, "sha256").hexdigest()
                output.unlink()
            return result
        finally:
            cleanup(name)
    labels = json.loads(command(["docker", "image", "inspect", tag, "--format",
                                 "{{json .Config.Labels}}"], timeout=30))
    if labels.get(LABEL) != media["version"]:
        raise RuntimeError("Media image label mismatch")
    shipped = hashes(tag)
    if project == "memories" and hashes("local/memories-rkmpp:v11-smoke") != shipped:
        raise RuntimeError("Different multimedia binaries in tested and shipped images")
    return {**media, "files": shipped}
