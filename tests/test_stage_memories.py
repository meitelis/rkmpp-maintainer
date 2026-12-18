import hashlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import stage_memories as m

JOB = "/workspace/jobs/memories-11.1.5-4056648f"
ID = "sha256:" + "a" * 64
INFO = b"""<info><id>memories_rkmpp_v11</id><version>1.1.30</version>
<dependencies><nextcloud min-version="35" max-version="35"/></dependencies></info>"""
CURRENT = ID, m.TAG, "live-container"
NC = "11.1.5", "1.1.30", 35


def make_tar(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return stream.getvalue()


def result():
    return dict(job=JOB, project="memories", image="local/memories-rkmpp:candidate-11.1.5-4056648f",
                target="11.1.5", status="built", finished_at="now", image_id=ID,
                helper_sha256="b"*64, hardware_qualification=dict(ok=True, failed=0,
                passed=3, suites={name: 1 for name in m.SUITES},
                go_vod_sha256=hashlib.sha256(b"bin").hexdigest()))


class MemoriesTests(unittest.TestCase):
    def test_exact_official_version_only(self):
        state = {"memories:11.1.5": {"status": "built", "job": JOB}}
        self.assertEqual(m.job_for(state, "11.1.5"), JOB)
        self.assertIsNone(m.job_for(state, "11.1.4"))
        state["memories:11.1.5"]["status"] = "failed"
        self.assertIsNone(m.job_for(state, "11.1.5"))
        state["memories:11.1.5"] = {"status": "built", "job": JOB+"/.."}
        with self.assertRaises(ValueError):
            m.job_for(state, "11.1.5")

    def test_all_device_suites(self):
        r = result()
        m.check_result(JOB, r)
        r["hardware_qualification"]["suites"].pop("api-tests.log")
        with self.assertRaises(ValueError):
            m.check_result(JOB, r)

    def test_bundle_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / m.BUNDLE
            for extra in ("", "../outside", "/absolute"):
                files = {"appinfo/info.xml": INFO, "js/player.js": b"player"}
                if extra:
                    files[extra] = b"bad"
                data = make_tar({m.HELPER + "/" + k: v for k, v in files.items()})
                digest = hashlib.sha256(data).hexdigest()
                path.write_bytes(data)
                if extra:
                    with self.assertRaises(ValueError):
                        m.bundle(path, digest, 35)
                else:
                    self.assertEqual(m.bundle(path, digest, 35), (files, (1, 1, 30)))
                    with self.assertRaises(ValueError):
                        m.bundle(path, "0"*64, 35)
                    with self.assertRaises(ValueError):
                        m.bundle(path, digest, 36)

    @patch.object(m, "exists", return_value=False)
    @patch.object(m, "image")
    def test_same_id_allowed_no_downgrade(self, image, exists):
        image.return_value = ID, (11, 1, 5)
        self.assertEqual(m.check_tags(result(), CURRENT), image.return_value)
        for ref in (("bad", (11, 1, 5)), ("newer", (11, 1, 6))):
            image.return_value = ref
            with self.assertRaises(ValueError):
                m.check_tags(result(), CURRENT)

    def test_no_helper_switch_before_verified_container(self):
        with patch.object(m, "live", return_value=(ID, "pinned", CURRENT[2])):
            with self.assertRaises(ValueError):
                m.synchronize(None, result(), {}, (1, 1, 30), NC, CURRENT)


@unittest.skipUnless(sys.platform == "linux", "Atomic helper exchange requires Linux")
class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.old = {"appinfo/info.xml": INFO, "js/player.js": b"old"}
        self.new = {**self.old, "js/player.js": b"new"}
        self.app = self.folder / m.HELPER
        for name, data in self.old.items():
            (self.app / name).parent.mkdir(parents=True)
            (self.app / name).write_bytes(data)
        self.enterContext(patch.object(m, "APP", self.app))
        self.enterContext(patch.object(m, "live", return_value=CURRENT))
        self.enterContext(patch.object(m, "installed", return_value=NC))
        self.enterContext(patch.object(m, "refresh"))
        self.ping = self.enterContext(patch.object(m, "handshake", return_value="0.7.3"))
        self.labels = {m.OPT_IN: "true"}
        self.enterContext(patch.object(m, "docker", side_effect=lambda *args:
            make_tar({"go-vod": b"bin"}) if args[0] == "cp" else json.dumps(self.labels)))

    def sync(self):
        m.synchronize(self.folder, result(), self.new, (1, 1, 30), NC, CURRENT)

    def test_backup_and_activation(self):
        self.sync()
        self.assertEqual(m.live_files(self.app), self.new)
        self.assertEqual(m.live_files(next(self.folder.glob("previous-*"))), self.old)
        self.assertTrue((self.folder / "applied.json").exists())

    def test_no_opt_in_no_changes(self):
        self.labels.clear()
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(m.live_files(self.app), self.old)

    def test_no_changes_when_already_matching(self):
        self.new = self.old
        self.sync()
        self.assertFalse(list(self.folder.glob("previous-*")))

    def test_failure_restores_and_blocks_repeat(self):
        self.ping.side_effect = ["0.7.3", "wrong", "0.7.3"]
        with self.assertRaisesRegex(ValueError, "Post-install"):
            self.sync()
        self.assertEqual(m.live_files(self.app), self.old)
        self.assertTrue((self.folder / "sync-pending").exists())
        with self.assertRaisesRegex(ValueError, "previous helper failure"):
            self.sync()
