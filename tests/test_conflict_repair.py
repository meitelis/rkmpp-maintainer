import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import maintainer
from agent import AgentBlocked, run_agent
from profiles import reconcile_segment_options


ARGS = "go-vod/ffmpeg/args.go"
PHP = "lib/Service/BinExt.php"
FINISH = dict(action="finish", summary="Reviewed the merged source",
              review_complete=True, blockers=[])


class ConflictRepairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / ARGS
        self.file.parent.mkdir(parents=True)
        self.hunk = "<<<<<<< local\nfork\n=======\nupstream\n>>>>>>> other"
        self.file.write_text("// line\n" * 414 + self.hunk + "\n")

    def test_merge_1115_timecode_option_preserves_conditional_copy_flags(self):
        flags = "movflags=+frag_discont+negative_cts_offsets"
        old = '\t\t"-hls_segment_options", "' + flags + ':use_editlist=0",'
        new = old.replace("editlist=0", "editlist=0:write_tmcd=off")
        local = '\t\t"-hls_segment_options", segmentOptions,'
        prefix = ('\tsegmentOptions := "' + flags + '"\n\tif s.Copy && !s.AudioOnly {\n'
                  '\t\tsegmentOptions += "+skip_sidx"\n\t}\n\tsegmentOptions += ":use_editlist=0"\n')
        text = prefix + self.hunk.replace("fork", local).replace("upstream", new) + "\n"
        fixed = reconcile_segment_options(text, old, new)
        self.assertEqual(fixed, prefix.replace("editlist=0", "editlist=0:write_tmcd=off") + local + "\n")
        for bad in [text.replace("+skip_sidx", "+different"), text + self.hunk,
                    text.replace("tmcd=off", "tmcd=on")]:
            self.assertEqual(reconcile_segment_options(bad, old, new), bad)
        self.assertEqual(reconcile_segment_options(text, "different", new), text)

    def test_local_hunk_first_and_partial_repair_cannot_finish(self):
        actions = iter([FINISH,
                        dict(action="replace", path=ARGS, old="<<<<<<< local\n", new=""),
                        FINISH,
                        dict(action="replace", path=ARGS, old=self.hunk.split("\n", 1)[1], new="both"),
                        FINISH])
        calls = []

        def respond(_, messages, **kwargs):
            calls.append((messages, kwargs["allowed_actions"]))
            return json.dumps(next(actions))

        with patch("agent.complete", side_effect=respond):
            result = run_agent(self.root, self.root, "repair", lambda _: "official", "local",
                               "memories", self.root / "trace", conflict_paths=[ARGS])
        self.assertIn("415: <<<<<<< local", calls[0][0][-2]["content"])
        for _, allowed in calls[:-1]:
            self.assertNotIn("finish", allowed)
        self.assertIn("finish", calls[-1][1])
        self.assertEqual(result["source_edits"], 2)
        self.assertTrue(self.file.read_text().endswith("both\n"))

    def test_protected_conflict_stops_before_inference(self):
        protected = ARGS.replace(".go", "_test.go")
        self.file.rename(self.root / protected)
        with self.assertRaisesRegex(AgentBlocked, "protected file"):
            run_agent(self.root, self.root, "repair", lambda _: "", "local",
                      "memories", self.root / "trace", conflict_paths=[protected])

    def test_job_retry_keeps_failure_and_uses_same_job_transcript(self):
        notes = ["Resolve upstream merge conflict: " + ARGS]
        with patch("maintainer.prepare", return_value=(self.root, self.root, notes, [ARGS])), \
                patch("maintainer.Docker") as docker, patch("maintainer.run_agent") as review, \
                patch("maintainer.validate", side_effect=RuntimeError("Unresolved merge conflict: " + ARGS)), \
                patch("maintainer.candidate_source_digest", return_value="a" * 64):
            review.return_value = {"summary": "done", "review_complete": True}
            result = maintainer.run_job("memories", {"repair_rounds": 2, "agent_turns": 48},
                                        self.root, "11.1.5")
            self.assertEqual(result["status"], "failed")
            first, retry = review.call_args_list
            self.assertEqual(first.kwargs["conflict_paths"], [ARGS])
            self.assertEqual(retry.kwargs["previous_transcript"], first.args[6])
            self.assertTrue(retry.kwargs["retry"])
            self.assertIn("Unresolved merge conflict: " + ARGS, retry.args[2][:200])
            docker.return_value.build.assert_not_called()

    def test_retry_reuses_only_verified_pages_and_requires_new_decision(self):
        official = self.root / PHP
        official.parent.mkdir(parents=True)
        official.write_text("line\n" * 644)
        self.file.write_text("source\n")
        read = dict(action="read", path=ARGS)
        pages = [dict(action="upstream", path=PHP, start=i) for i in range(1, 645, 79)]
        change = dict(action="replace", path=ARGS, old="source", new="edited")

        def run(name, replies, previous=None):
            actions = iter(replies)
            run_agent(self.root, self.root, "review", lambda _: "", "local", "memories",
                      self.root / name, required_observations={"read": [ARGS], "upstream": [PHP]},
                      responder=lambda *_: json.dumps(next(actions)),
                      previous_transcript=previous, retry=bool(previous))
            return [json.loads(line) for line in (self.root / name).read_text().splitlines()]

        run("initial", [read, change, *pages, FINISH])
        records = run("retry", [read, FINISH], self.root / "initial")
        self.assertEqual([r["reused_read"] for r in records], [True] * 9 + [False, False])
        self.assertEqual(self.file.read_text(), "edited\n")
        official.write_text("changed\n")
        records = run("last", [pages[0], FINISH], self.root / "retry")
        self.assertEqual([r["reused_read"] for r in records], [True, False, False])
        self.assertIn("changed", records[1]["result"])
