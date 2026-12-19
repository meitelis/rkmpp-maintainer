from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest
from unittest.mock import patch

import media_updates as media
import maintainer
from scripts import stage_immich as immich, stage_memories as memories


PIN = {"version": "8.1.3-2", "digest": "sha256:" + "a"*64}
FILES = {k: "5"*64 for k in ("ffmpeg", "ffprobe", "lib/librockchip_mpp.so.1", "lib/librga.so.2")}
VERIFIED = {"dependency_refresh": True, "media_pin": PIN, "media_verified": {**PIN, "files": FILES}}


class MediaUpdates(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_strict_release_source(self):
        url = media.asset_url(PIN["version"])
        asset = {"digest": PIN["digest"], "name": url.split("/")[-1], "browser_download_url": url}
        release = {"tag_name": "v8.1.3-2", "assets": [asset]}
        self.assertEqual(media.discover_media(lambda _: release), PIN)
        for override in ({"prerelease": True}, {"draft": True}, {"tag_name": "v8.1.3-rc"},
                         {"assets": [asset, asset]}, {"assets": [{**asset, "digest": None}]},
                         {"assets": [{**asset, "browser_download_url": "https://other.invalid/file"}]}):
            with self.assertRaises(ValueError):
                media.discover_media(lambda _: {**release, **override})

    def test_idempotent_pin_and_no_rollback(self):
        for project, stage in (("immich", "rkmpp"), ("memories", "media")):
            recipe = self.root / media.RECIPES[project]
            recipe.parent.mkdir(exist_ok=True)
            recipe.write_text("FROM app AS " + stage + "\nRUN true\n")
            final = recipe.parent / "Dockerfile.rkmpp"
            if project == "memories":
                final.write_text("FROM scratch\n")
            media.pin(self.root, project, PIN)
            first = recipe.read_bytes()
            media.pin(self.root, project, PIN)
            self.assertEqual(first, recipe.read_bytes())
            self.assertIn("ADD --checksum=" + PIN["digest"], recipe.read_text())
            self.assertIn(media.LABEL, final.read_text())
            for override in ({"version": "8.1.3-1"}, {"digest": "sha256:" + "b"*64}):
                with self.assertRaises(RuntimeError):
                    media.pin(self.root, project, {**PIN, **override})
            media.pin(self.root, project, {**PIN, "version": "8.1.3-10"})
            self.assertEqual(recipe.read_text().count(media.START), 1)
            self.assertNotIn("8.1.3-2", recipe.read_text())

    def test_failed_refresh_preserves_previous_delivery_then_succeeds_once(self):
        key = "memories:11.1.5"
        job = self.root / "jobs/memories-11.1.5-1234abcd"
        job.mkdir(parents=True)
        old = {"status": "built", "job": str(job)}
        state = self.root / "state.json"
        state.write_text(json.dumps({key: old}))
        (job / "result.json").write_text(json.dumps(old))
        args = SimpleNamespace(action="once", ignore_window=True, publish=False, no_agent=False)
        record = {"project": "memories", "latest": "11.1.5", "current": "11.1.5", "update": False}
        new = self.root / "jobs/memories-11.1.5-1234abce"
        new.mkdir()
        good = {**VERIFIED, "status": "built", "job": str(new), "candidate_verified": True,
                "delivery": {"image_id": "id"}}
        (new / "result.json").write_text(json.dumps(good))
        def poll():
            return maintainer.poll_releases(args, {"track_jellyfin_ffmpeg": True}, self.root, "coding")
        with patch("maintainer.discover", return_value=[record]), \
                patch("media_updates.discover_media", return_value=PIN), \
                patch("media_updates.monitor_drivers", return_value={}), \
                patch("maintainer.run_job", side_effect=[{"status": "failed", "job": str(new)}, good]) as run:
            self.assertTrue(poll()[1])
            self.assertEqual(json.loads(state.read_text())[key], old)
            self.assertTrue(run.call_args.kwargs["refresh"])
            self.assertFalse(poll()[1])
            self.assertEqual(json.loads(state.read_text())[key]["job"], str(new))
            poll()
            self.assertEqual(run.call_count, 2)

    def test_release_and_runtime_planned_together(self):
        record = dict(project="immich", latest="4.0.0", current="3.4.3", update=True)
        self.assertEqual(media.plan(self.root, record, {}, PIN), ("immich:4.0.0", {"media": PIN}))

    def test_no_unverified_or_duplicate_promotion(self):
        self.assertTrue(immich.newer_runtime(VERIFIED, "8.1.3-1"))
        self.assertTrue(immich.newer_runtime(VERIFIED, ""))
        self.assertFalse(immich.newer_runtime(VERIFIED, "8.1.3-2"))
        self.assertFalse(immich.newer_runtime(VERIFIED, "8.1.3-10"))
        self.assertFalse(immich.newer_runtime({}, ""))
        with self.assertRaises(ValueError):
            immich.newer_runtime({**VERIFIED, "media_verified": {**PIN, "files": {}}}, "")

    def test_memories_refresh_preserves_unique_tags(self):
        data = dict(**VERIFIED, target="11.1.5", image_id="fresh", image="candidate")
        with patch.object(memories, "exists", return_value=False), \
                patch.object(memories, "media_label", return_value="8.1.3-1"), \
                patch.object(memories, "image", return_value=("old", (11, 1, 5))):
            self.assertEqual(memories.check_tags(data, ("old", "", ""))[0], "fresh")
            with patch.object(memories, "exists", return_value=True), self.assertRaises(ValueError):
                memories.check_tags(data, ("old", "", ""))

    def test_immich_refresh_requires_newer_revision_and_same_major(self):
        live = json.dumps({immich.LABEL: "3.4.3"}).encode()
        with patch.object(immich, "docker", side_effect=[live, b"tag", live, b"tag", live]), \
                patch.object(immich, "inspect", return_value=("id", (3, 4, 3))), \
                patch.object(immich, "media_label", side_effect=["8.1.3-1", "8.1.3-2"]):
            self.assertTrue(immich.stage_needed((3, 4, 3), VERIFIED))
            self.assertFalse(immich.stage_needed((3, 4, 3), VERIFIED))
            with self.assertRaisesRegex(ValueError, "major-version"):
                immich.stage_needed((4, 0, 0), VERIFIED)
