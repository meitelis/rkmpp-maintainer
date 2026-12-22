import json
import unittest
from unittest.mock import patch, call

import maintainer
from scripts import stage_immich as stage


REV = "a" * 40
SERVER_ID = "sha256:" + "1" * 64
ML_ID = "sha256:" + "2" * 64


class PairTests(unittest.TestCase):
    def setUp(self):
        self.images = {
            SERVER_ID: {"Id": SERVER_ID, "Architecture": "arm64", "Os": "linux",
                        "Config": {"Labels": {stage.LABEL: "4.0.1", stage.REVISION: REV,
                                              stage.MEDIA_LABEL: "8.1.3-2"}}},
            stage.ML_REPO + ":v4.0.1-rknn": {
                "Id": ML_ID, "Architecture": "arm64", "Os": "linux",
                "Config": {"Labels": {"org.opencontainers.image.version": "v4.0.1",
                                      "org.opencontainers.image.revision": REV,
                                      "org.opencontainers.image.source": "https://github.com/immich-app/immich"}}},
        }

    def mock_docker(self, *args):
        if args[:2] == ("image", "pull"):
            self.assertEqual(args[2:], ("--platform", "linux/arm64", stage.ML_REPO + ":v4.0.1-rknn"))
            return b""
        self.assertEqual(args[:2], ("image", "inspect"))
        return json.dumps([self.images[args[2]]]).encode()

    def test_exact_arm64_pair_and_wrong_revision(self):
        with patch.object(stage, "docker", side_effect=self.mock_docker):
            self.assertEqual(stage.prepare_pair(SERVER_ID, "4.0.1", REV), (SERVER_ID, ML_ID))
            with self.assertRaises(ValueError):
                stage.prepare_pair(SERVER_ID, "4.0.1", "f"*40)
            ml = self.images[stage.ML_REPO + ":v4.0.1-rknn"]
            ml["Architecture"] = "amd64"
            with self.assertRaises(ValueError):
                stage.prepare_pair(SERVER_ID, "4.0.1", REV)
            ml["Architecture"] = "arm64"
            ml["Config"]["Labels"]["org.opencontainers.image.revision"] = "b"*40
            with self.assertRaises(ValueError):
                stage.prepare_pair(SERVER_ID, "4.0.1", REV)

    def test_failed_pull_never_retags(self):
        with patch.object(stage, "docker", side_effect=[self.mock_docker("image", "inspect", SERVER_ID),
                                                       RuntimeError("unavailable")]) as docker:
            with self.assertRaises(RuntimeError):
                stage.prepare_pair(SERVER_ID, "4.0.1", REV)
            self.assertEqual(docker.call_count, 2)
            self.assertEqual(docker.call_args.args[1], "pull")

    def test_missing_ml_repaired_without_new_release(self):
        with patch.object(stage, "read_json", return_value={}), \
                patch.object(stage, "image_id", side_effect=[SERVER_ID,None,SERVER_ID,None]), \
                patch.object(stage, "docker", side_effect=self.mock_docker), \
                patch.object(stage, "publish_pair") as publish:
            stage.stage()
            publish.assert_called_once_with(SERVER_ID, ML_ID)

    def test_healthy_pair_does_not_contact_registry(self):
        with patch.object(stage, "image_id", side_effect=[SERVER_ID, ML_ID]), \
                patch.object(stage, "image_info", side_effect=[
                    (SERVER_ID, {stage.LABEL:"4.0.1",stage.REVISION:REV}),
                    (ML_ID,self.images[stage.ML_REPO + ":v4.0.1-rknn"]["Config"]["Labels"])]), \
                patch.object(stage, "prepare_pair") as pull:
            stage.repair_ml()
            pull.assert_not_called()

    def test_change_during_repair_leaves_new_tags_alone(self):
        with patch.object(stage, "image_id", side_effect=[SERVER_ID,None,"new-server"]), \
                patch.object(stage, "docker", side_effect=self.mock_docker), \
                patch.object(stage, "publish_pair") as publish:
            with self.assertRaisesRegex(ValueError, "changed"):
                stage.repair_ml()
            publish.assert_not_called()

    def test_rollback_retry_and_idempotence(self):
        original = {stage.ML: "old-ml", stage.SERVER: "old-server"}
        tags = original.copy()
        def tag(*args):
            self.assertEqual(args[:2], ("image", "tag"))
            if args[2] == SERVER_ID and fail:
                raise RuntimeError("second tag failed")
            tags[args[3]] = args[2]
        with patch.object(stage, "docker", side_effect=tag) as docker, \
                patch.object(stage, "image_id", side_effect=tags.get), \
                patch.object(stage, "media_label", return_value="8.1.3-2"), \
                patch.object(stage, "inspect", return_value=("id", (4, 0, 1))):
            fail = True
            with self.assertRaises(RuntimeError):
                stage.publish_pair(SERVER_ID, ML_ID)
            self.assertEqual(tags, original)
            fail = False
            docker.reset_mock()
            stage.publish_pair(SERVER_ID, ML_ID)
            self.assertEqual(tags, {stage.ML:ML_ID, stage.SERVER:SERVER_ID})
            stage.publish_pair(SERVER_ID, ML_ID)
            self.assertEqual(docker.call_args_list, [call("image","tag",ML_ID,stage.ML),
                                                     call("image","tag",SERVER_ID,stage.SERVER)])

    def test_v4_checks_new_alias_and_refuses_a_major_jump(self):
        live = json.dumps({stage.LABEL:"4.0.0"}).encode()
        with patch.object(stage, "docker", side_effect=[live, b"existing", live]), \
                patch.object(stage, "inspect", return_value=(SERVER_ID, (4,0,1))) as check:
            self.assertFalse(stage.stage_needed((4,0,1)))
            check.assert_called_once_with(stage.SERVER)
            with self.assertRaisesRegex(ValueError, "major-version"):
                stage.stage_needed((5,0,0))

    def test_only_exact_original_parent_can_use_pinned_port(self):
        with patch("maintainer.git", return_value="newer-main") as git:
            maintainer.use_immich_port("folder")
            git.assert_called_once_with("folder","rev-parse","HEAD")
        for monitor, action in [(True, "checkout"), (False, "restore")]:
            parent = maintainer.IMMICH_V4_PARENT
            with patch("maintainer.git", side_effect=[parent,"",parent,"",""]) as git, \
                    patch("maintainer.current_version", return_value="4.0.0"):
                maintainer.use_immich_port("folder", monitor=monitor)
                self.assertEqual(git.call_args_list[3].args[1], action)
