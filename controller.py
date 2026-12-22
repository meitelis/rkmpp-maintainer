"""Local-only release service. Portainer owns all deployment decisions."""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

from core import locked, save_json
from media_updates import discover_media, monitor_drivers
from release_pipeline import build, verify_recovery
from release_source import HERE, SEEDS, latest, plan, public
from runner import Docker
from schedule import admission, seconds_until_next_night, window


def utc():
    return dt.datetime.now(dt.timezone.utc)


def log(status, **fields):
    print(json.dumps({"time":utc().isoformat(), "status":status, **fields}), flush=True)


def read(path):
    return json.loads(path.read_text()) if path.exists() else {}


class Controller:
    def __init__(self, workspace, config):
        self.home = workspace.resolve()
        self.config = config
        self.queue = self.home / "release-queue.json"
        self.index = self.home / "state.json"  # compatibility contract with both host importers
        self.poll = max(60, config.get("night_poll_seconds", 900))
        self.projects = list(SEEDS)

    def commit(self, project, entry, result):
        request = entry["request"]
        index = read(self.index)
        key = project + ":" + request["target"]
        record = {"status":"built", "job":result["job"], "last_attempt_at":entry["started"],
                  "attempts":entry["attempts"]}
        index[key] = record
        index[key + ":ffmpeg:" + request["package"]["version"]] = record
        save_json(self.index, index)
        self.state.pop(project, None)
        self.state["last"] = project
        save_json(self.queue, self.state)
        log("verified export awaiting host staging", project=project, version=request["target"], job=result["job"])

    def failure(self, project, entry, error):
        # The same inputs have a finite retry allowance across restarts.
        failed = entry["attempts"] >= self.config.get("release_max_attempts", 3)
        delay = min(3600, 900 * 2 ** min(entry["attempts"] - 1, 2))
        entry.update(status="blocked" if failed else "retry", error=str(error)[-500:],
                     due=(utc() + dt.timedelta(seconds=delay)).isoformat())
        self.state["last"] = project
        save_json(self.queue, self.state)
        log(entry["status"], project=project, version=entry["request"]["target"],
            attempts=entry["attempts"], reason=entry["error"], next_attempt=None if failed else entry["due"])

    def recover(self, project, entry):
        request = entry["request"]
        if (request["project"] != project or not re.fullmatch(r"\d+\.\d+\.\d+", request["target"])
                or type(entry["attempts"]) is not int or entry["attempts"] < 1 or not entry["started"]):
            raise ValueError("Invalid interrupted request")
        try:
            name = entry["job"]
            if not re.fullmatch(project + "-" + re.escape(request["target"]) + "-[0-9a-f]{8}", name):
                raise ValueError("Invalid interrupted job")
            folder = self.home / "jobs" / name
            path = folder / "result.json"
            if folder.parent.is_symlink() or folder.is_symlink() or path.is_symlink():
                raise ValueError("Unsafe interrupted job")
            result = read(path)
            if result.get("status") == "running":
                result.update(status="interrupted", finished_at=utc().isoformat())
                save_json(path, result)
            verify_recovery(folder, request, result)
        except Exception as error:
            self.failure(project, entry, f"Recovery failed: {error}")
            return
        self.commit(project, entry, result)

    def start(self, request, attempts):
        project, target = request["project"], request["target"]
        name = f"{project}-{target}-{uuid.uuid4().hex[:8]}"
        entry = dict(job=name, request=request, attempts=attempts + 1, started=utc().isoformat(), status="running")
        self.state[project] = entry
        save_json(self.queue, self.state)
        try:
            result = build(self.home / "jobs" / name, request, self.config,
                           lambda phase: log(phase, project=project, version=target, job=name))
        except Exception as error:
            self.failure(project, entry, error)
            return False
        self.commit(project, entry, result)
        return True

    def cycle(self, check=False, manual=False):
        self.state = read(self.queue)
        unavailable = set()
        if not check:
            # On restart the old model can still own the RAM needed for admission.
            if not getattr(self, "cleaned", False):
                Docker(self.config, self.home).reap()
                self.cleaned = True
            for project in self.projects:
                try:
                    entry = self.state.get(project, {})
                    if entry.get("status") == "running":
                        self.recover(project, entry)
                except Exception as error:
                    # Preserve unreadable requests or uncommitted deliveries for inspection.
                    unavailable.add(project)
                    log("recovery error", project=project, reason=str(error)[-400:])
        if not manual and not check and not window(self.config)["allowed"]:
            return seconds_until_next_night(self.config), int(bool(unavailable))
        package = discover_media(public)
        if not check:
            history = self.home / "media-discovery.json"
            previous = read(history)
            if previous.get("observed_date") != utc().date().isoformat():
                save_json(history, {"observed_date":utc().date().isoformat(), "jellyfin_ffmpeg":package,
                                    "driver_heads":monitor_drivers(public)})
        index = read(self.index)
        wait, code = (min(self.poll, 300), 1) if unavailable else (self.poll, 0)
        # Discover both before running either. Alternate the first slot after every job.
        pending = []
        for project in self.projects:
            if project in unavailable:
                continue
            try:
                target = latest(project)
                request = plan(project, self.home, index, target, package)
                log("update available" if request else "current", project=project,
                    version=target, ffmpeg=package["version"])
                if not request or check:
                    continue
                entry = self.state.get(project, {})
                if entry.get("request") != request:
                    entry = {}
                if entry.get("status") == "blocked":
                    log("blocked", project=project, reason=entry["error"])
                    code = 1
                    continue
                if entry.get("status") == "retry":
                    left = int((dt.datetime.fromisoformat(entry["due"]) - utc()).total_seconds())
                    if left > 0:
                        wait = min(wait, left + 1)
                        code = max(code, 2)
                        continue
                pending.append((request, entry.get("attempts", 0)))
            except Exception as error:
                log("discovery error", project=project, reason=str(error)[-400:])
                wait, code = min(wait, 300), 1
        pending.sort(key=lambda pair: pair[0]["project"] == self.state.get("last"))
        for request, attempts in pending:
            rules = self.config["work_window"]
            limits = dict(rules, max_cpu_percent=self.config.get("night_cpu_ceiling", 75))
            gate = admission(dict(self.config, work_window=limits), "coding")
            if not gate["allowed"]:
                log("waiting", project=request["project"], **gate)
                return min(wait, gate["retry_seconds"]), 2
            if not self.start(request, attempts):
                code = 1
            if not manual:
                return 5, code  # Refresh metadata after a potentially long build.
        return wait, code

    def run(self, action):
        while True:
            try:
                if action == "watch" and os.environ.get("AUTO_UPDATE") != "true":
                    log("idle", reason="AUTO_UPDATE disabled")
                    wait, code = self.poll, 0
                else:
                    with locked(self.home / "maintainer.lock"):
                        wait, code = self.cycle(check=action == "check", manual=action == "once")
            except Exception as error:
                log("controller error", reason=str(error)[-500:])
                wait, code = 90, 1
            if action != "watch":
                return code
            now = utc()
            pause = max(1, min(wait, seconds_until_next_night(self.config, now)))
            log("sleeping", next_check_utc=(now + dt.timedelta(seconds=pause)).isoformat())
            time.sleep(pause)


def main():
    # Keep manual diagnostics available without importing the old automation.
    if len(sys.argv) > 1 and sys.argv[1] in {"idle","prepare","run","smoke","runtime-check","accept-deployment"}:
        os.execv(sys.executable, [sys.executable, str(HERE / "maintainer.py"), *sys.argv[1:]])
    os.environ.pop("GITHUB_TOKEN", None)
    os.environ.pop("AUTO_PUBLISH", None)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["watch","check","once"])
    parser.add_argument("--workspace", type=Path, default=Path(os.environ.get("WORKSPACE", "/workspace")))
    parser.add_argument("--config", type=Path, default=HERE / "config.json")
    parser.add_argument("--repo", choices=SEEDS)
    args = parser.parse_args()
    controller = Controller(args.workspace, read(args.config))
    if args.repo:
        controller.projects = [args.repo]
    return controller.run(args.action)


if __name__ == "__main__":
    sys.exit(main())
