import io
import json
import tarfile
import unittest
from unittest.mock import patch
from scripts import stage_immich as stage


JOB = "/workspace/jobs/immich-3.4.3-3ca347dd"


class StageTests(unittest.TestCase):
    def test_only_completed_immich_by_version(self):
        state = {"memories:12.0.0": {"status": "built"},
                 "immich:3.4.11": {"status": "failed"},
                 "immich:3.4.10": {"status": "publication-pending",
                                   "job": JOB.replace("3.4.3", "3.4.10")},
                 "immich:3.4.3": {"status": "built", "job": JOB}}
        self.assertEqual(stage.newest(state)[0], (3, 4, 10))
        state["immich:3.4.10"]["job"] = JOB + "/../../wrong"
        with self.assertRaises(ValueError):
            stage.newest(state)

    def test_reject_incomplete_or_wrong_hardware(self):
        result = dict(status="built", project="immich", job=JOB, target="3.4.3",
                      image="local/immich-rkmpp:candidate-3.4.3-3ca347dd",
                      finished_at="now", image_id="sha256:" + "a"*64,
                      hardware_qualification=dict(passed=38, required_cases=38, failed=0))
        stage.check_result(JOB, result)
        for override in (dict(status="running"), dict(job="other"), dict(image="other"),
                         dict(finished_at=None), dict(hardware_qualification=dict(
                             passed=37, required_cases=37, failed=0))):
            with self.assertRaises(ValueError):
                stage.check_result(JOB, {**result, **override})

    @patch.object(stage, "inspect", return_value=("id", (3, 4, 5)))
    @patch.object(stage, "docker", side_effect=[b'{"cc.immich-rkmpp.upstream-version":"3.4.2"}',
                                               b'{"cc.immich-rkmpp.upstream-version":"3.4.2"}',
                                               b"some-id"])
    def test_no_downgrades_or_repeat_import(self, docker, inspect):
        self.assertFalse(stage.stage_needed((3, 4, 2)))
        self.assertFalse(stage.stage_needed((3, 4, 4)))

    def test_filtered_archive_strips_tags_and_extra_objects(self):
        import tempfile
        from pathlib import Path
        config = "blobs/sha256/" + "a"*64
        layer = "blobs/sha256/" + "b"*64
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "image.tar"
            for tags in (["candidate"], ["candidate", "unrelated"]):
                with tarfile.open(archive, "w") as tar:
                    manifest = [{"RepoTags": tags, "Config": config, "Layers": [layer]}]
                    for name, data in {"manifest.json": json.dumps(manifest).encode(),
                                       "index.json": b"bad", "repositories": b"bad",
                                       config: b"config", layer: b"layer"}.items():
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        tar.addfile(info, io.BytesIO(data))
                output = io.BytesIO()
                if len(tags) > 1:
                    with self.assertRaises(ValueError):
                        stage.filtered_archive(archive, output)
                    continue
                stage.filtered_archive(archive, output)
                output.seek(0)
                with tarfile.open(fileobj=output) as saved:
                    self.assertEqual(saved.getnames(), ["manifest.json", config, layer])
                    self.assertEqual(json.load(saved.extractfile("manifest.json"))[0]["RepoTags"], [])
