import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import maintainer


class ReviewHoldTest(unittest.TestCase):
    def test_budget_counts_distinct_observations_and_finish(self):
        self.assertEqual(maintainer.review_floor({"read": ["a", "a"], "diff": ["a"]}), 3)

    def test_model_stays_unloaded_for_impossible_review(self):
        changes = [f"server/src/{i}.ts" for i in range(650)]
        with tempfile.TemporaryDirectory() as temp:
            w = Path(temp)
            with patch("maintainer.prepare", return_value=(w, w, [], changes)), \
                    patch("maintainer.git", return_value="abc"), patch("maintainer.Docker") as cls:
                result = maintainer.run_job("immich", {"agent_turns":48, "repair_rounds":2}, w, "4.0.0")
            cls.return_value.model.assert_not_called()
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["review_hold"], {"fork_base":"abc", "minimum":652, "turns":48})

    def test_watcher_holds_only_this_baseline_and_budget(self):
        rec = {"project":"immich", "current":"3.4.3", "latest":"4.0.0", "update":True, "fork_base":"abc"}
        args = argparse.Namespace(action="watch", publish=False, no_agent=False)
        config = {"agent_turns":48, "release_max_attempts":1}
        held = {"status":"failed", "job":"job", "review_hold":{"fork_base":"abc","turns":48,"minimum":652}}
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"AUTO_UPDATE":"true","AUTO_PUBLISH":"false"}), \
                patch("maintainer.discover", return_value=[rec]), patch("maintainer.admission", return_value={"allowed":True}), \
                patch("maintainer.run_job", return_value=held) as run:
            w = Path(temp)
            for base, turns, expected in [("abc",48,1), ("abc",48,1), ("abc",700,2), ("def",48,3)]:
                rec["fork_base"], config["agent_turns"] = base, turns
                maintainer.poll_releases(args, config, w, "coding")
                self.assertEqual(run.call_count, expected)
            self.assertEqual(json.loads((w / "state.json").read_text())["immich:4.0.0"]["attempts"], 1)
