"""Independent service tests. No network, Docker socket or model weights required."""
import contextlib
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import controller as c
import runner
import release_source as source
from core import save_json
from evidence import candidate_source_digest
from profiles import git

FF = {"version":"8.1.3-2", "digest":"sha256:" + "a"*64}
IMAGE = "sha256:" + "1"*64
OK = json.dumps(dict(action="finish", review_complete=True, blockers=[], summary="Compatible"))


class ControllerTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.config = json.loads((c.HERE / "config.json").read_text())
        self.worker = c.Controller(self.root, self.config)
        self.worker.projects = ["immich"]
        self.seed = self.root / "seeds/immich"
        self.seed.mkdir(parents=True)
        git(self.seed, "init", "-q")
        self.save_version(self.seed, "4.0.0")
        (self.seed / "Dockerfile.rkmpp").write_text("ADD --checksum=" + FF["digest"] + " " +
                                                    source.media.asset_url(FF["version"]) + " /ff.deb\n")
        path = self.seed / "overlays/server/src/controllers/video-stream.controller.ts"
        path.parent.mkdir(parents=True)
        path.write_text("first\n" + "work\n"*1100 + "last\n")
        git(self.seed, "add", ".")
        save_json(self.seed.parent / "immich.json", dict(commit=c.SEEDS["immich"],
                                                         digest=candidate_source_digest(self.seed)))
        stack.enter_context(patch.dict(os.environ, {"AUTO_UPDATE":"true","AUTO_PUBLISH":"true"}, clear=True))
        stack.enter_context(patch.object(source, "HERE", self.root))
        stack.enter_context(patch("controller.Docker"))
        stack.enter_context(patch("controller.monitor_drivers", return_value={}))
        stack.enter_context(patch("controller.window", return_value={"allowed":True}))
        self.gate = stack.enter_context(patch("controller.admission", return_value={"allowed":True}))
        self.ff = stack.enter_context(patch("controller.discover_media", return_value=FF))
        self.latest = stack.enter_context(patch("controller.latest", return_value="4.0.1"))
        self.docker = stack.enter_context(patch("release_pipeline.Docker")).return_value
        self.docker.model.return_value = contextlib.nullcontext("local")
        self.docker.hardware.return_value = dict(ok=True, image_id=IMAGE, arch="arm64", failed=0, passed=38)
        self.docker.export.return_value = IMAGE
        stack.enter_context(patch("release_pipeline.require_space"))
        self.config["disk_reserve_bytes"] = 0
        stack.enter_context(patch("release_pipeline.media_updates.inspect_media", return_value=FF))
        stack.enter_context(patch("release_pipeline.verify_release_image", return_value={"image_id":IMAGE}))
        stack.enter_context(patch("release_pipeline.prepare", side_effect=self.prepare))
        self.model = stack.enter_context(patch("release_review.complete", return_value=OK))

    def save_version(self, root, target):
        save_json(root / "upstream.json", dict(version=target, commit=target[-1]*40))

    def prepare(self, job, request):
        root = job / "source"
        source.snapshot(Path(request["source"]), request["digest"], root)
        self.save_version(root, request["target"])
        (root / ("version-" + request["target"])).write_text("local file\n")
        return {"project":"immich","baseline":request["old"],"target":request["target"],
                "changes":[], "merge_notes":[], "upstream_commit":request["target"][-1]*40}

    def test_midnight_followed_by_two_releases_without_publishing(self):
        self.latest.return_value = "4.0.0"
        self.assertEqual(self.worker.cycle(), (900, 0))
        for version in ["4.0.1", "4.0.2"]:
            self.latest.return_value = version
            self.assertEqual(self.worker.cycle(), (5, 0))
            self.assertEqual(self.worker.cycle(), (900, 0))
        last = Path(c.read(self.worker.index)["immich:4.0.2"]["job"])
        self.assertTrue((last / "source/version-4.0.1").exists())
        self.assertTrue((last / "source/version-4.0.2").exists())
        self.assertFalse((last / "candidate.diff").exists())
        self.assertEqual(self.docker.build.call_count, 2)
        self.assertEqual(self.model.call_count, 8)
        self.assertEqual(self.gate.call_args[0][0]["work_window"]["max_cpu_percent"], 75)
        self.assertFalse((self.seed / "version-4.0.1").exists())

    def test_idle_retries_share_public_metadata_without_token(self):
        with patch.object(source, "_responses", {}), patch.object(source, "http_json") as get, \
                patch("release_source.time.monotonic", side_effect=[0, 90, 900]):
            for _ in range(3):
                source.public("repos/example/releases/latest")
            self.assertEqual(get.call_count, 2)
            self.assertFalse(get.call_args.kwargs)

    def test_failed_runtime_upgrade_preserves_published_state(self):
        self.worker.cycle()
        state = self.worker.index.read_bytes()
        self.ff.return_value = {"version":"8.1.3-3", "digest":"sha256:" + "b"*64}
        self.docker.export.return_value = "sha256:" + "2"*64
        self.assertEqual(self.worker.cycle()[1], 1)
        self.assertEqual(state, self.worker.index.read_bytes())
        self.assertEqual(c.read(self.worker.queue)["immich"]["status"], "retry")
        self.worker.cycle()
        self.assertEqual(self.docker.build.call_count, 2)

    def test_restart_after_export_commits_once(self):
        with patch.object(self.worker, "commit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.worker.cycle()
        self.assertFalse(self.worker.index.exists())
        self.worker.cycle()
        self.assertIn("immich:4.0.1", c.read(self.worker.index))
        self.docker.build.assert_called_once()

    def test_bad_result_after_restart_does_not_replace_previous_delivery(self):
        self.worker.cycle()
        previous = self.worker.index.read_bytes()
        self.latest.return_value = "4.0.2"
        with patch.object(self.worker, "commit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.worker.cycle()
        entry = c.read(self.worker.queue)["immich"]
        result = self.root / "jobs" / entry["job"] / "result.json"
        result.write_text("{")
        self.worker.cycle()
        self.assertEqual(self.worker.index.read_bytes(), previous)
        retry = c.read(self.worker.queue)["immich"]
        self.assertEqual((retry["status"], retry["attempts"]), ("retry", 1))
        self.assertEqual(result.read_text(), "{")
        self.assertEqual(self.docker.build.call_count, 2)

    def test_unreadable_request_isolated_from_other_project(self):
        self.worker.projects = ["memories", "immich"]
        malformed = {"status": "running", "job": "../invalid"}
        save_json(self.worker.queue, {"memories": malformed})
        self.assertEqual(self.worker.cycle(), (5, 1))
        self.assertEqual(c.read(self.worker.queue)["memories"], malformed)
        self.assertIn("immich:4.0.1", c.read(self.worker.index))
        self.latest.assert_called_once_with("immich")

    def test_recovery_rejects_replaced_result_link(self):
        self.model.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.worker.cycle()
        entry = c.read(self.worker.queue)["immich"]
        path = self.root / "jobs" / entry["job"] / "result.json"
        original = path.rename(self.root / "original.json")
        path.symlink_to(original)
        self.worker.cycle()
        self.assertTrue(path.is_symlink())
        self.assertEqual(c.read(original)["status"], "running")
        self.assertEqual(c.read(self.worker.queue)["immich"]["status"], "retry")
        self.assertFalse(self.worker.index.exists())

    def test_fully_cached_retry_skips_model_and_repeats_independent_checks(self):
        self.docker.checks.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.worker.cycle()
        self.worker.cycle()
        queue = c.read(self.worker.queue)
        queue["immich"]["due"] = "2000-01-01T00:00:00+00:00"
        save_json(self.worker.queue, queue)
        self.docker.checks.side_effect = None
        self.assertEqual(self.worker.cycle(), (5, 0))
        self.docker.model.assert_called_once()
        self.assertEqual(self.model.call_count, 4)
        self.assertEqual(self.docker.checks.call_count, 2)
        self.docker.hardware.assert_called_once()
        self.docker.export.assert_called_once()

    def test_page_limit_stops_reading_before_model_start(self):
        self.config["max_review_pages"] = 1
        def too_many():
            yield "local", "first", 0, "page"
            yield "local", "second", 0, "page"
            self.fail("read past the first excess page")
        with patch("release_review.pages", return_value=too_many()):
            self.assertEqual(self.worker.cycle(), (5, 1))
        self.assertIn("page budget", c.read(self.worker.queue)["immich"]["error"])
        self.docker.model.assert_not_called()
        self.docker.build.assert_not_called()

    def test_device_probe_is_named_and_cleaned_on_failure(self):
        docker = runner.Docker({"node_image": "node"}, self.root)
        with patch.object(docker, "verify"), patch.object(docker, "cleanup") as cleanup, \
                patch("runner.command", side_effect=[IMAGE, "arm64", RuntimeError("missing device")]) as run:
            with self.assertRaisesRegex(RuntimeError, "missing device"):
                docker.hardware("immich", self.root / "source", "candidate", "hardware.log")
        probe = run.call_args.args[0]
        name = probe[probe.index("--name") + 1]
        self.assertTrue(name.startswith("rkmpp-maintainer-"))
        self.assertIn("rkmpp.maintainer.transient=true", probe)
        self.assertEqual(probe[-4:], ["/dev/dri", "/dev/dma_heap", "/dev/mpp_service", "/dev/rga"])
        cleanup.assert_called_once_with(name)

    def test_recover_crash_reuses_pages_without_repeating_all_calls(self):
        self.model.side_effect = [OK, OK, KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            self.worker.cycle()
        self.worker.cycle()
        queue = c.read(self.worker.queue)
        self.assertEqual(queue["immich"]["status"], "retry")
        queue["immich"]["due"] = dt.datetime(2000,1,1,tzinfo=dt.timezone.utc).isoformat()
        save_json(self.worker.queue, queue)
        self.model.side_effect = None
        self.worker.cycle()
        self.assertEqual(self.model.call_count, 5)
        self.docker.build.assert_called_once()

    def test_source_mutation_never_exported(self):
        def mutate(project, root, tag, path):
            (root / "unexpected").write_text("changed")
        self.docker.build.side_effect = mutate
        self.worker.cycle()
        self.assertFalse(self.worker.index.exists())
        self.docker.export.assert_not_called()

    def test_failed_hardware_preserves_previous_delivery(self):
        self.docker.hardware.return_value["failed"] = 1
        self.worker.cycle()
        self.docker.export.assert_not_called()
        self.assertFalse(self.worker.index.exists())

    def test_no_model_turns_spent_on_lists_or_repeated_reads(self):
        self.model.return_value = '{"action":"list"}'
        self.worker.cycle()
        self.model.assert_called_once()
        self.docker.build.assert_not_called()
        self.assertNotIn("list", self.model.call_args.kwargs["allowed_actions"])

    def test_deferral_does_not_consume_attempt(self):
        self.gate.return_value = {"allowed":False, "retry_seconds":90}
        self.assertEqual(self.worker.cycle(), (90, 2))
        self.assertFalse(self.worker.queue.exists())
        self.gate.return_value = {"allowed":True}
        self.worker.cycle()
        self.docker.build.assert_called_once()

    def test_other_project_outage_does_not_block_immich(self):
        self.worker.projects = ["memories", "immich"]
        self.latest.side_effect = [OSError("unavailable"), "4.0.1"]
        self.worker.cycle()
        self.assertIn("immich:4.0.1", c.read(self.worker.index))

    def test_production_restart_cap_and_new_release(self):
        self.model.return_value = '{"action":"block","reason":"unsupported"}'
        for attempt in range(3):
            self.worker.cycle()
            queue = c.read(self.worker.queue)
            self.assertEqual(queue["immich"]["attempts"], attempt+1)
            queue["immich"]["due"] = dt.datetime(2000,1,1,tzinfo=dt.timezone.utc).isoformat()
            save_json(self.worker.queue, queue)
        self.worker.cycle()
        self.assertEqual(self.model.call_count, 3)
        self.latest.return_value = "4.0.2"
        self.model.return_value = OK
        self.worker.cycle()
        self.docker.build.assert_called_once()

    def test_new_major_or_changed_package_digest_require_review(self):
        with self.assertRaises(ValueError):
            source.plan("immich", self.root, {}, "5.0.0", FF)
        with self.assertRaises(ValueError):
            source.plan("immich", self.root, {}, "4.0.0", dict(FF, digest="different"))

    def test_tampering_with_full_source_fails_closed(self):
        self.worker.cycle()
        folder = Path(c.read(self.worker.index)["immich:4.0.1"]["job"])
        (folder / "source/version-4.0.1").write_text("tampered")
        self.latest.return_value = "4.0.2"
        self.assertEqual(self.worker.cycle()[1], 1)
        self.docker.build.assert_called_once()
