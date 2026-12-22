import datetime
import hashlib
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent
import maintainer as m


class LocalImmich(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.workspace = Path(area.name)
        self.fork = self.workspace / "fork"
        self.fork.mkdir()
        m.git(self.fork, "init", "-q")
        self.manifest(self.fork, 0)
        m.git(self.fork, "add", ".")
        m.git(self.fork, "-c", "user.name=Test", "-c", "user.email=t@example.org",
              "commit", "-qm", "base")
        self.state = {}

    def manifest(self, root, n):
        m.save_json(root / "upstream.json", {"version": f"4.0.{n}", "commit": str(n) * 40})

    def checkout(self, name):
        root = self.workspace / name
        m.git(self.fork, "clone", "-q", str(self.fork), str(root))
        return root

    def qualify(self, root, n, status="built"):
        tag = f"4.0.{n}"
        job = self.workspace / "jobs" / f"immich-{tag}-aaaaaaaa"
        job.mkdir(parents=True)
        self.manifest(root, n)
        (root / f"file{n}").write_text("reviewed\n")
        m.git(root, "add", "-N", "--", ".")
        diff = (m.git(root, "diff", "HEAD") + "\n").encode()
        (job / "candidate.diff").write_bytes(diff)
        image = "sha256:" + "a" * 64
        meta = dict(project="immich", target=tag)
        m.save_json(job / "release.json", dict(**meta, fork_base=m.git(root, "rev-parse", "HEAD"),
                                               upstream_commit=str(n) * 40))
        m.save_json(job / "result.json", dict(**meta, job=str(job), status=status, finished_at="done",
            kind="release-candidate", candidate_verified=True, agent_review={"review_complete": True},
            image_id=image, delivery={"image_id": image}, hardware_qualification={"ok": True, "image_id": image},
            media_verified={"version": "8.1.3-2", "digest": "a"},
            candidate_diff_sha256=hashlib.sha256(diff).hexdigest(),
            candidate_source_sha256=m.candidate_source_digest(root)))
        self.state["immich:" + tag] = dict(job=str(job), status=status)
        m.save_json(self.workspace / "state.json", self.state)
        return job

    def test_two_successive_local_bases_and_ffmpeg_without_a_merge(self):
        self.qualify(self.checkout("first"), 1, "publication-pending")
        second = self.checkout("second")
        self.assertEqual(m.local_immich_base(self.workspace, second, "4.0.2", False), "1" * 40)
        self.qualify(second, 2)
        for target, refresh in [("4.0.2", True), ("4.0.3", False)]:
            root = self.checkout(target)
            self.assertEqual(m.local_immich_base(self.workspace, root, target, refresh), "2" * 40)
            for n in (1, 2):
                self.assertEqual((root / f"file{n}").read_text(), "reviewed\n")
            self.assertEqual(m.git(root, "rev-parse", "HEAD"), m.git(self.fork, "rev-parse", "HEAD"))
        with self.assertRaisesRegex(RuntimeError, "older"):
            m.local_immich_base(self.workspace, self.checkout("rollback"), "4.0.1", False)

    def test_refuse_tampering_and_missing_review(self):
        job = self.qualify(self.checkout("first"), 1)
        path = job / "result.json"
        result = json.loads(path.read_text())
        for change in (dict(agent_review={}), dict(candidate_source_sha256="bad"), dict(delivery={})):
            m.save_json(path, {**result, **change})
            with self.assertRaises(RuntimeError):
                m.local_immich_base(self.workspace, self.checkout(next(iter(change))), "4.0.2", False)
        m.save_json(path, result)
        (job / "candidate.diff").write_text("tampered")
        with self.assertRaisesRegex(RuntimeError, "Unverified"):
            m.local_immich_base(self.workspace, self.checkout("bad"), "4.0.2", False)

    def test_pending_pr_does_not_block_local_dependency_update_or_duplicate_build(self):
        self.qualify(self.checkout("app"), 1, "publication-pending")
        args = SimpleNamespace(action="watch", publish=False, no_agent=False)
        config = json.loads((m.HERE / "config.json").read_text())
        record = dict(project="immich", current="4.0.0", latest="4.0.1", update=True)
        with patch.dict(os.environ, {"AUTO_UPDATE":"true","AUTO_PUBLISH":"true"}, clear=True), \
                patch("maintainer.discover", return_value=[record]), \
                patch("maintainer.media_updates.monitor_drivers", return_value={}), \
                patch("maintainer.media_updates.discover_media") as media, \
                patch("maintainer.admission", return_value={"allowed":True}), \
                patch("maintainer.publish_existing") as publish, patch("maintainer.run_job") as run:
            media.return_value = {"version":"8.1.3-2","digest":"a"}
            m.poll_releases(args, config, self.workspace, "coding")
            run.assert_not_called()
            media.return_value = {"version":"8.1.3-3","digest":"b"}
            run.return_value = dict(status="built", job="new", delivery={}, candidate_verified=True)
            m.poll_releases(args, config, self.workspace, "coding")
            publish.assert_not_called()
            self.assertEqual(run.call_count, 1)
            self.assertFalse(run.call_args.kwargs["publish_code"])
            self.assertTrue(run.call_args.kwargs["refresh"])

    def test_expired_token_fallback_is_read_only(self):
        error = urllib.error.HTTPError("url", 401, "bad credentials", {}, None)
        with patch.dict(os.environ, {"GITHUB_TOKEN":"expired"}), \
                patch("maintainer.http_json", side_effect=[error, [], error]) as request:
            self.assertEqual(m.github("repos/immich-app/immich/releases?per_page=100"), [])
            self.assertFalse(request.call_args.kwargs)
            with self.assertRaises(urllib.error.HTTPError):
                m.github("repos/example/test/pulls", {"title":"test"})

    def test_overnight_rechecks_preserve_short_retries_and_midnight(self):
        config = json.loads((m.HERE / "config.json").read_text())
        now = datetime.datetime(2026, 12, 22, tzinfo=datetime.timezone.utc)
        with patch.dict(os.environ, {"AUTO_UPDATE": "true"}):
            self.assertEqual(m.watch_delay(config, 86400, now), 900)
            self.assertEqual(m.watch_delay(config, 90, now), 90)
            self.assertEqual(m.watch_delay(config, 86400, now - datetime.timedelta(seconds=5)), 6)
            self.assertGreater(m.watch_delay(config, 86400, now.replace(hour=9)), 3600)

    def test_large_review_still_shows_every_page_to_model(self):
        paths = [f"server/src/{i}.ts" for i in range(9)]
        pages = []
        def respond(endpoint, messages, **kwargs):
            progress = json.loads(messages[-1]["content"].split("\n", 1)[1])
            self.assertLessEqual(len(progress["observations"]), 2)
            if pages:
                self.assertIn(pages[-1], messages[-2]["content"])
            if not progress["required_pages"]:
                return json.dumps(dict(action="finish", summary="Reviewed files", review_complete=True, blockers=[]))
            page, = progress["required_pages"]
            self.assertNotIn("finish", kwargs["allowed_actions"])
            self.assertIn(page["action"], kwargs["allowed_actions"])
            pages.append(page["path"] if page["action"] == "diff" else "4.0.0")
            return json.dumps(dict(action=page["action"], path=page["path"], start=page["next_start"]))
        with patch("agent.complete", side_effect=respond):
            review = agent.run_agent(self.fork, self.fork, "review", lambda p: "change " + p, "local",
                "immich", self.workspace / "trace", required_observations={"diff":paths, "read":["upstream.json"]})
        self.assertTrue(review["review_complete"])
        self.assertEqual(pages, paths + ["4.0.0"])
