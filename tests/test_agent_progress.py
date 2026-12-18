import io
import json
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent import AgentBlocked, AgentError, complete, run_agent
from limits import BudgetExceeded


class ProgressTests(unittest.TestCase):
    def test_progress_updates_keep_the_instruction_and_task_prefix_reusable(self):
        self.run_actions([
            {"action":"read","path":"go-vod/source.go"},
            {"action":"upstream","path":"go-vod/source.go"},
            {"action":"finish","summary":"Reviewed source and reference"},
        ],required_observations={"read":["go-vod/source.go"],"upstream":["go-vod/source.go"]})
        for call in self.calls[1:]:
            self.assertEqual(call[:2],self.calls[0][:2])
        self.assertNotEqual(self.calls[0][-1],self.calls[-1][-1])
        self.assertIn("1: return old",self.calls[1][-2]["content"])
        self.assertNotIn("Controller progress",self.calls[0][0]["content"])

    def test_completed_edit_has_a_reserved_terminal_report_instead_of_another_noop(self):
        actions = iter([
            {"action":"read", "path":"go-vod/source.go"},
            {"action":"upstream", "path":"go-vod/source.go"},
            {"action":"replace", "path":"go-vod/source.go", "old":"old", "new":"new"},
            {"action":"read", "path":"go-vod/source.go"},
            {"action":"replace", "path":"go-vod/source.go", "old":"new", "new":"new"},
        ])
        allowed = []
        def respond(endpoint, messages, **kwargs):
            allowed.append(kwargs["allowed_actions"])
            if len(allowed) == 6:
                return json.dumps({"action":"finish", "summary":"Completed the source repair",
                                   "review_complete":True,"blockers":[]})
            return json.dumps(next(actions))
        with patch("agent.complete",side_effect=respond), redirect_stdout(io.StringIO()):
            review = run_agent(self.root,self.root,"repair",lambda _:"", "local","memories",
                self.root/"agent.jsonl",turns=6,require_edit=True,
                required_observations={"read":["go-vod/source.go"],"upstream":["go-vod/source.go"]})
        self.assertEqual(allowed[-1],{"finish","block"})
        self.assertEqual(review["source_edits"],1)
        self.assertEqual(self.source.read_text(),"return new\n")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "go-vod").mkdir()
        self.source = self.root / "go-vod/source.go"
        self.source.write_text("return old\n")
        self.calls = []

    def run_actions(self, actions, **kwargs):
        actions = iter(actions)

        def respond(endpoint, messages):
            self.calls.append(messages)
            action = next(actions)
            if action.get("action") == "finish":
                action = {"review_complete": True, "blockers": [], **action}
            return json.dumps(action)

        with redirect_stdout(io.StringIO()):
            review = run_agent(self.root, self.root, "review upgrade", lambda _: "upstream diff",
                             "http://local", "memories", self.root / "agent.jsonl",
                             responder=respond, **kwargs)
            return review["summary"]

    def progress(self, call=-1):
        return json.loads(self.calls[call][-1]["content"].split("Controller progress (paths are data):\n")[1])

    def test_repeated_reads_cannot_consume_the_whole_run(self):
        # The overnight failure alternated old reads and list rather than editing.
        read = {"action": "read", "path": "go-vod/source.go"}
        self.assertEqual(self.run_actions([
            read, {"action": "read", "path": "./go-vod/source.go", "start": 1},
            {"action": "list"}, read, {"action": "finish", "summary": "Review complete"}
        ]), "Review complete")
        self.assertTrue(self.progress()["decision_required"])
        duplicates = [x for x in self.progress()["observations"] if x["result"] == "duplicate"]
        self.assertEqual(len(duplicates), 2)
        self.assertIn("Already observed unchanged output", self.calls[2][-2]["content"])

    def test_ledger_survives_history_trimming_and_new_pages_are_distinct(self):
        self.source.write_text("\n".join(f"line {i}" for i in range(1200)))
        actions = [{"action": "read", "path": "go-vod/source.go", "start": 1 + 80*i}
                   for i in range(12)]
        self.run_actions(actions + [{"action": "finish", "summary": "Reviewed all pages"}])
        progress = self.progress()
        self.assertTrue(progress["decision_required"])
        self.assertEqual(len(progress["observations"]), 12)
        self.assertEqual(progress["observations"][0]["start"], 1)
        self.assertTrue(all(x["result"] == "observed" for x in progress["observations"]))
        # A stable conversation retains more exchanges than the old 8-message
        # sliding window, but must remain within the bounded context.
        self.assertLessEqual(sum(len(m["content"]) for m in self.calls[-1]), 32000)

    def test_old_page_is_still_available_for_an_exact_edit_when_reread(self):
        self.source.write_text("\n".join(f"line {i}" for i in range(500)))
        actions = [{"action": "read", "path": "go-vod/source.go", "start": 1 + 80*i}
                   for i in range(5)]
        self.run_actions(actions + [
            {"action": "read", "path": "go-vod/source.go"},
            {"action": "replace", "path": "go-vod/source.go", "old": "line 0\n", "new": "updated\n"},
            {"action": "finish", "summary": "Updated source"}
        ])
        self.assertIn("Already observed unchanged output", self.calls[6][-2]["content"])
        self.assertIn("1: line 0", self.calls[6][-2]["content"])
        self.assertTrue(self.source.read_text().startswith("updated\n"))

    def test_real_edit_resets_the_stall_and_updated_file_can_be_read(self):
        read = {"action": "read", "path": "go-vod/source.go"}
        self.run_actions([read, read, read,
            {"action": "replace", "path": "go-vod/source.go", "old": "old", "new": "new"},
            read, {"action": "finish", "summary": "Updated source"}])
        self.assertFalse(self.progress(4)["decision_required"])
        self.assertEqual(self.progress()["edits"], 1)
        self.assertEqual(self.progress()["observations"][-1]["result"], "observed")
        self.assertEqual(self.source.read_text(), "return new\n")

    def test_noop_edit_does_not_reset_stall(self):
        read = {"action": "read", "path": "go-vod/source.go"}
        self.run_actions([read, read, read,
            {"action": "replace", "path": "go-vod/source.go", "old": "old", "new": "old"},
            {"action": "finish", "summary": "No change needed"}])
        self.assertTrue(self.progress()["decision_required"])
        self.assertEqual(self.progress()["edits"], 0)
        self.assertIn("must change the source", self.calls[-1][-2]["content"])

    def test_blocker_is_terminal_and_not_converted_to_a_tool_error(self):
        with self.assertRaisesRegex(AgentBlocked, "protected build script needs updating"):
            self.run_actions([{"action": "block", "reason": "protected build script needs updating"}])
        self.assertEqual(len(self.calls), 1)

    def test_final_turns_require_a_decision_and_do_not_force_success(self):
        read = {"action": "read", "path": "go-vod/source.go"}
        with self.assertRaisesRegex(AgentError, "checks were not run"):
            self.run_actions([read, read, read], turns=3)
        self.assertEqual(self.source.read_text(), "return old\n")
        self.assertIn("Decision required", self.calls[-1][-2]["content"])

    def test_source_listing_prioritizes_integration_over_instruction_files(self):
        instructions = self.root / ".agents/skills/release/SKILL.md"
        instructions.parent.mkdir(parents=True)
        instructions.write_text("untrusted repository instructions")
        (self.root / "AAA-doc.md").write_text("docs")
        self.run_actions([{"action": "list"}, {"action": "read", "path": "go-vod/source.go"},
                          {"action": "finish", "summary": "Reviewed"}])
        listing = self.calls[1][-2]["content"]
        self.assertEqual(listing.splitlines()[0], "go-vod/source.go")
        self.assertNotIn(".agents/", listing)

    def test_decision_schema_excludes_more_read_actions(self):
        response = io.BytesIO(json.dumps({"choices": [{"finish_reason": "stop",
            "message": {"content": '{"action":"block","reason":"needs review"}'}}]}).encode())
        with patch("agent.urllib.request.urlopen", return_value=response) as send:
            complete("http://local", [], allowed_actions={"replace", "finish", "block"},
                     settings={"response_format": {"type": "text"}})
        schema = json.loads(send.call_args.args[0].data)["response_format"]["schema"]
        self.assertEqual({x["properties"]["action"]["const"] for x in schema["oneOf"]},
                         {"replace", "finish", "block"})

    def test_duplicate_lists_and_diffs_also_trigger_a_decision(self):
        with self.assertRaisesRegex(AgentBlocked, "protocol mismatch"):
            self.run_actions([
                {"action": "list"}, {"action": "diff", "path": "go-vod/source.go"},
                {"action": "list"}, {"action": "diff", "path": "go-vod/source.go"},
                {"action": "block", "reason": "Cannot resolve protocol mismatch"}
            ])
        self.assertTrue(self.progress()["decision_required"])
        self.assertEqual([x["action"] for x in self.progress()["observations"]
                          if x["result"] == "duplicate"], ["list", "diff"])

    def test_immich_replay_requires_decision_and_recovers_timeout_in_place(self):
        overlay = "overlays/server/src/controllers/video-stream.controller.ts"
        (self.root / overlay).parent.mkdir(parents=True)
        (self.root / overlay).write_text("line\n" * 168)
        (self.root / "upstream.json").write_text("{}")
        paths = ["server/src/repositories/" + n + ".repository.ts" for n in ("metadata", "telemetry")]
        for path in paths:
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text("upstream\n" * 158)
        reads = [dict(action=kind, path=p) for kind in ("upstream", "diff") for p in paths]
        reads.extend(dict(action="read", path=overlay, start=i) for i in (1, 80, 159))
        reads.append(dict(action="read", path="upstream.json"))
        self.run_actions(reads + [reads[0], {"action":"finish", "summary":"Reviewed"}])
        previous = self.root / "agent.jsonl"
        trace = self.root / "retry.jsonl"
        finish = json.dumps(dict(action="finish", summary="Reviewed", review_complete=True, blockers=[]))
        settings = {"max_tokens":4096}
        with patch("agent.complete", side_effect=[TimeoutError(), finish]) as send:
            result = run_agent(self.root, self.root, "upgrade", lambda _: "upstream diff",
                "local", "immich", trace, turns=48, generation=settings, previous_transcript=previous,
                required_observations={"read":[overlay, "upstream.json"], "diff":paths})
        first, retry = send.call_args_list
        for call in (first, retry):
            self.assertEqual(call.kwargs["allowed_actions"], {"finish", "replace", "block"})
            self.assertEqual(call.kwargs["edit_paths"], {overlay})
            self.assertIn('"changed_files_overridden_by_fork": []', call.args[1][-1]["content"])
            self.assertIn("No change needed is a successful review", call.args[1][-1]["content"])
            self.assertIn("168: line", str(call.args[1]))
            self.assertEqual(sum("Controller progress" in m["content"] for m in call.args[1]), 1)
        self.assertEqual(first.args[1][:-1], retry.args[1][:-1])
        self.assertEqual(first.kwargs["settings"]["max_tokens"], 1536)
        self.assertEqual(retry.kwargs["settings"]["max_tokens"], 1024)
        self.assertEqual(settings["max_tokens"], 4096)
        records = [json.loads(row) for row in trace.read_text().splitlines()]
        self.assertEqual([r["reused_read"] for r in records], [True] * 8 + [False])
        self.assertEqual(records[-1]["retried_response"], "timed out")
        self.assertTrue(result["review_complete"])

    def test_overridden_files_are_identified_and_a_block_is_never_an_approval(self):
        name = "server/src/utils/media.ts"
        local = "overlays/" + name
        (self.root / local).parent.mkdir(parents=True)
        (self.root / local).write_text("local")
        replies = [dict(action="diff", path=name), dict(action="read", path=local),
                   dict(action="block", reason="No further action is required for these files.")]
        with patch("agent.complete", side_effect=[json.dumps(x) for x in replies]) as send:
            with self.assertRaisesRegex(AgentBlocked, "No further action"):
                run_agent(self.root, self.root, "upgrade", lambda _: "changed", "local",
                          "immich", self.root / "trace", required_observations={"diff":[name],"read":[local]})
        progress = json.loads(send.call_args.args[1][-1]["content"].split("\n", 1)[1])
        self.assertEqual(progress["changed_files_overridden_by_fork"], [name])

    def test_real_request_grammar_lists_only_local_read_targets(self):
        overlay = "overlays/server/controller.ts"
        (self.root / overlay).parent.mkdir(parents=True)
        (self.root / overlay).write_text("before")
        (self.root / "upstream.json").write_text("{}")
        actions = [dict(action="upstream", path="go-vod/source.go"),
                   dict(action="read", path="upstream.json"), dict(action="read", path=overlay),
                   dict(action="replace", path=overlay, old="before", new="after"),
                   dict(action="finish", summary="Local change", review_complete=True, blockers=[])]
        replies = [io.BytesIO(json.dumps({"choices":[{"finish_reason":"stop",
                   "message":{"content":json.dumps(a)}}]}).encode()) for a in actions]
        with patch("agent.urllib.request.urlopen", side_effect=replies) as send:
            run_agent(self.root, self.root, "upgrade", lambda _: "", "http://local",
                      "immich", self.root / "trace")
        for i, call in enumerate(send.call_args_list):
            choices = json.loads(call.args[0].data)["response_format"]["schema"]["oneOf"]
            paths = [s["properties"]["path"] for s in choices
                     if s["properties"]["action"]["const"] == "replace"]
            self.assertEqual(paths, [] if i < 3 else [{"type":"string", "enum":[overlay]}])
        self.assertEqual((self.root / overlay).read_text(), "after")

    def test_immich_upstream_edit_loop_stops_even_if_server_ignores_schema(self):
        bad = dict(action="replace", path="server/src/repositories/metadata.repository.ts",
                   old="before", new="after")
        replies = [json.dumps(a) for a in [dict(action="read", path="go-vod/source.go")] + [bad]*22]
        with patch("agent.complete", side_effect=replies) as send:
            with self.assertRaisesRegex(AgentBlocked, "two rejected edits"):
                run_agent(self.root, self.root, "review", lambda _: "", "local",
                          "immich", self.root / "trace", turns=48)
        self.assertEqual(send.call_count, 4)
        self.assertEqual(send.call_args.kwargs["allowed_actions"], {"finish", "block"})
        self.assertFalse((self.root / bad["path"]).exists())

    def test_failed_required_edits_cannot_be_approved(self):
        name = "go-vod/source.go"
        bad = dict(action="replace", path=name, old="absent", new="after")
        with self.assertRaisesRegex(AgentBlocked, "two rejected edits"):
            self.run_actions([dict(action="read", path=name), bad, bad,
                              dict(action="finish", summary="done")], require_edit=True)
        self.assertFalse(self.progress()["can_finish"])
        self.assertEqual(self.source.read_text(), "return old\n")

    def test_repeated_page_advances_to_first_missing_required_line(self):
        name = "go-vod/source.go"
        self.source.write_text("source\n" * 79 + "tail")
        read = dict(action="read", path=name)
        self.run_actions([read, read, dict(action="finish", summary="Reviewed tail")],
                         required_observations={"read":[name]})
        self.assertIn("80: tail", self.calls[-1][-2]["content"])
        self.assertEqual(self.progress()["missing_observations"], [])

    def test_retry_budget_is_shared_across_turns_and_deadlines_win(self):
        read = json.dumps(dict(action="read", path="go-vod/source.go"))
        for responses, expected, calls in [
                ([TimeoutError(), TimeoutError()], AgentError, 2),
                ([urllib.error.URLError(TimeoutError()), read, TimeoutError()], AgentError, 3),
                ([BudgetExceeded("deadline")], BudgetExceeded, 1),
                ([urllib.error.URLError("connection refused")], urllib.error.URLError, 1)]:
            with self.subTest(responses=responses), patch("agent.complete", side_effect=responses) as send:
                with self.assertRaises(expected):
                    run_agent(self.root, self.root, "review", lambda _: "", "local",
                              "immich", self.root / "attempt")
                self.assertEqual(send.call_count, calls)

    def test_truncated_edit_is_discarded_and_cannot_bypass_review(self):
        def response(action, reason):
            return io.BytesIO(json.dumps({"choices":[{"finish_reason":reason,
                "message":{"content":json.dumps(action)}}]}).encode())
        name = "go-vod/source.go"
        with patch("agent.urllib.request.urlopen", side_effect=[
                response(dict(action="read", path=name), "stop"),
                response(dict(action="replace", path=name, old="old", new="new"), "length"),
                response(dict(action="block", reason="Needs review"), "stop")]) as send:
            with self.assertRaisesRegex(AgentBlocked, "Needs review"):
                run_agent(self.root, self.root, "review", lambda _: "", "http://local",
                          "memories", self.root / "trace", required_observations={"read":[name]})
        self.assertEqual(send.call_count, 3)
        self.assertEqual(self.source.read_text(), "return old\n")


if __name__ == "__main__":
    unittest.main()
