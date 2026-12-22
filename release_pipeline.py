"""One isolated release job. Only a verified export may enter the staging index."""
import datetime as dt
import hashlib
import json
import os
import tarfile
import traceback

import media_updates
from core import save_json
from delivery import verify_release_image
from evidence import candidate_source_digest, record_runtime, save_manifest
from limits import job_budget, require_space
from profiles import validate
from release_review import review
from release_source import HERE, prepare
from runner import Docker


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def qualified(job, request):
    path = job / "result.json"
    if not path.is_file():
        return None
    r = json.loads(path.read_text())
    if (r.get("status") != "built" or r.get("request") != request or r.get("job") != str(job)
            or not r.get("finished_at") or r.get("project") != request["project"]
            or r.get("target") != request["target"] or not r.get("candidate_verified")):
        return None
    if (r["candidate_source_sha256"] != candidate_source_digest(job / "source")
            or verify_release_image(job, r) != r["delivery"]):
        raise ValueError("Completed job changed before recovery")
    return r


def build(job, request, config, notify):
    workspace = job.parent.parent
    project, target = request["project"], request["target"]
    tag = f"local/{project}-rkmpp:candidate-{target}-{job.name[-8:]}"
    result = dict(kind="release-candidate", project=project, job=str(job), target=target,
                  request=request, status="running", started_at=now(), image=tag,
                  candidate_verified=False, deployment_approved=False, ready_to_deploy=False,
                  dependency_refresh=request["old"] == target, media_pin=request["package"])
    def progress(phase):
        result.update(phase=phase, updated_at=now())
        save_json(job / "result.json", result)
        notify(phase)

    def unchanged():
        if result["candidate_source_sha256"] != candidate_source_digest(root):
            raise ValueError("Reviewed source changed after review")

    job.mkdir(parents=True)
    root = job / "source"
    docker = Docker(config, workspace)
    try:
        if os.environ.get("MODEL_ENDPOINT"):
            raise ValueError("Automatic releases require the isolated local model")
        save_manifest(job, config, HERE)
        with job_budget(config, workspace):
            progress("preflight")
            require_space(workspace, config["build_free_bytes"])
            docker.verify()
            docker.reap()
            progress("source")
            release = prepare(job, request)
            diagnostic = ""
            for attempt in range(2):
                progress("starting local reviewer")
                with docker.model(profile="coding", metrics_path=job / f"model-runtime-{attempt}.json") as endpoint:
                    record_runtime(job, docker)
                    report = review(job, release, endpoint, config, progress, diagnostic)
                if report["review_complete"] is not True:
                    raise ValueError("Incomplete review")
                result.update(agent_review=report, candidate_source_sha256=report["source_sha256"])
                save_json(job / "agent-review.json", report)
                unchanged()
                if diagnostic and report["source_edits"] == 0:
                    raise ValueError("No repair for failed checks. Refusing identical rebuild")
                try:
                    progress("checks")
                    validate(root)
                    docker.checks(project, root, job / f"checks-{attempt}.log")
                    unchanged()
                    progress("building")
                    docker.build(project, root, tag, job / f"build-{attempt}.log")
                    unchanged()
                    progress("testing on RK3588")
                    hw = docker.hardware(project, root, tag, job / f"hardware-{attempt}.log")
                    unchanged()
                    if (hw.get("ok") is not True or hw.get("arch") != "arm64" or hw.get("failed") != 0
                            or not hw.get("image_id") or not hw.get("passed")):
                        raise ValueError("Incomplete hardware evidence")
                    result["hardware_qualification"] = hw
                    result["media_verified"] = media_updates.inspect_media(
                        tag, project, request["package"], job / f"hardware-{attempt}", docker.cleanup)
                    break
                except RuntimeError as error:
                    unchanged()
                    if attempt or result["dependency_refresh"]:
                        raise
                    docker.discard_failed_candidate(tag)
                    diagnostic = str(error)[-3000:] or "Independent checks failed"
                    (job / "repair-input.txt").write_text(diagnostic)
            progress("exporting")
            unchanged()
            result["image_id"] = docker.export(tag, job / "image.tar")
            if result["image_id"] != hw["image_id"]:
                raise ValueError("Hardware tested a different image")
            if project == "memories":
                bundle = job / "memories-helper.tar.gz"
                with tarfile.open(bundle, "w:gz") as archive:
                    archive.add(root / "memories_rkmpp_v11", arcname="memories_rkmpp_v11")
                with bundle.open("rb") as stream:
                    result["helper_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            unchanged()
            result.update(candidate_verified=True, artifact_status="validated-awaiting-owner-review")
            result["delivery"] = verify_release_image(job, result)
            result.update(status="built", phase="awaiting host staging", finished_at=now())
            save_json(job / "result.json", result)
            return result
    except Exception as error:
        result.update(status="failed", candidate_verified=False, artifact_status="blocked",
                      error=str(error)[-2000:], finished_at=now())
        (job / "error.txt").write_text(traceback.format_exc())
        save_json(job / "result.json", result)
        for name in ("image.tar", "image.tar.sha256", "memories-helper.tar.gz"):
            (job / name).unlink(missing_ok=True)
        try:
            docker.discard_failed_candidate(tag)
        except Exception as cleanup:
            (job / "cleanup-error.txt").write_text(str(cleanup))
        raise
