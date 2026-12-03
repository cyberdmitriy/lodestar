"""Tests for require_humanizer.py. Run: python3 -m unittest discover -s hooks"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import require_humanizer as rh  # noqa: E402

SLACK = "mcp__0000-slack__slack_send_message"
HOOK = os.path.join(os.path.dirname(__file__), "require_humanizer.py")


class Transcript:
    """Builds a transcript the way Claude Code writes it: one JSON entry per line, chained by parentUuid."""

    def __init__(self):
        self.lines = []
        self.n = 0

    def add(self, kind, content, parent="last", sidechain=False):
        self.n += 1
        uuid = f"u{self.n}"
        if parent == "last":
            parent = self.lines[-1]["uuid"] if self.lines else None
        self.lines.append({"type": kind, "uuid": uuid, "parentUuid": parent, "isSidechain": sidechain,
                           "message": {"role": kind, "content": content}})
        return uuid

    def user(self, text, **kw):
        return self.add("user", text, **kw)

    def tool(self, name, tool_input, tool_id, **kw):
        return self.add("assistant", [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}], **kw)

    def result(self, tool_id, is_error=False, **kw):
        return self.add("user", [{"type": "tool_result", "tool_use_id": tool_id, "is_error": is_error, "content": "ok"}], **kw)

    def humanizer(self, tool_id, **kw):
        self.tool("Skill", {"skill": "humanizer:humanizer"}, tool_id, **kw)
        return self.result(tool_id)

    def write(self):
        f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        f.write("\n".join(json.dumps(line) for line in self.lines) + "\n")
        f.close()
        return f.name


def decide(t, tool_name=SLACK, tool_input=None):
    path = t.write()
    try:
        return rh.decide({"tool_name": tool_name, "tool_input": tool_input or {"text": "hi"},
                          "transcript_path": path})
    finally:
        os.unlink(path)


class WhichTools(unittest.TestCase):
    def test_message_tools(self):
        for name in [SLACK, "mcp__clickup__clickup_create_comment", "mcp__ce300444-x__clickup_create_comment",
                     "mcp__gitlab-kessler__create_merge_request_thread", "mcp__422681be-x__send_message",
                     "mcp__69013972-x__slack_send_message_draft"]:
            self.assertTrue(rh.is_message_tool(name, {}), name)

    def test_other_tools(self):
        for name in ["Bash", "mcp__ccd_session_mgmt__send_message", "mcp__clickup__clickup_get_task",
                     "mcp__69013972-x__slack_read_thread", "SendMessage"]:
            self.assertFalse(rh.is_message_tool(name, {}), name)

    def test_task_update_counts_only_with_text(self):
        self.assertFalse(rh.is_message_tool("mcp__clickup__clickup_update_task", {"status": "done"}))
        self.assertTrue(rh.is_message_tool("mcp__clickup__clickup_update_task", {"description": "x"}))
        self.assertFalse(rh.is_message_tool("mcp__gitlab__update_merge_request", {"labels": ["a"]}))


class Decide(unittest.TestCase):
    def test_denies_without_humanizer(self):
        t = Transcript()
        t.user("send it")
        self.assertEqual(decide(t), rh.REASON)

    def test_allows_after_humanizer(self):
        t = Transcript()
        t.user("draft a reply")
        t.humanizer("h1")
        self.assertIsNone(decide(t))

    def test_humanizer_turns_before_the_ok_still_counts(self):
        t = Transcript()
        t.user("draft a reply")
        t.humanizer("h1")
        t.user("ok, post it")
        self.assertIsNone(decide(t))

    def test_one_run_covers_one_message(self):
        t = Transcript()
        t.humanizer("h1")
        t.tool(SLACK, {"text": "a"}, "s1")
        t.result("s1")
        self.assertEqual(decide(t), rh.REASON)

    def test_failed_send_does_not_use_up_the_run(self):
        t = Transcript()
        t.humanizer("h1")
        t.tool(SLACK, {"text": "a"}, "s1")
        t.result("s1", is_error=True)
        self.assertIsNone(decide(t))

    def test_user_slash_command_counts(self):
        t = Transcript()
        t.user("<command-name>/humanizer:humanizer</command-name> some text")
        self.assertIsNone(decide(t))

    def test_rewound_branch_is_ignored(self):
        t = Transcript()
        root = t.user("draft a reply")
        t.humanizer("h1")  # this branch is abandoned by a rewind
        t.user("start over", parent=root)
        self.assertEqual(decide(t), rh.REASON)

    def test_sidechain_humanizer_does_not_count(self):
        t = Transcript()
        t.user("draft")
        t.tool("Skill", {"skill": "humanizer:humanizer"}, "h1", sidechain=True)
        self.assertEqual(decide(t), rh.REASON)

    def test_non_message_tool_is_always_allowed(self):
        t = Transcript()
        t.user("read the thread")
        self.assertIsNone(decide(t, tool_name="mcp__x__slack_read_thread"))

    def test_unreadable_transcript_denies(self):
        reason = rh.decide({"tool_name": SLACK, "tool_input": {}, "transcript_path": "/nonexistent.jsonl"})
        self.assertTrue(reason.startswith(rh.REASON))


class Dashes(unittest.TestCase):
    def humanized(self):
        t = Transcript()
        t.user("send it")
        t.humanizer("h1")
        return t

    def test_em_dash_denies_even_after_humanizer(self):
        reason = decide(self.humanized(), tool_input={"text": "The logout — sadly — failed."})
        self.assertTrue(reason.startswith(rh.DASH_REASON))
        self.assertIn("The logout", reason)

    def test_en_dash_denies(self):
        reason = decide(self.humanized(), tool_input={"text": "Pages 10–12 are new."})
        self.assertTrue(reason.startswith(rh.DASH_REASON))

    def test_nested_field_is_checked(self):
        reason = decide(self.humanized(), tool_input={"blocks": [{"text": "Done — see stage."}]})
        self.assertTrue(reason.startswith(rh.DASH_REASON))

    def test_dash_without_humanizer_names_the_dash(self):
        t = Transcript()
        t.user("send it")
        self.assertTrue(decide(t, tool_input={"text": "a — b"}).startswith(rh.DASH_REASON))

    def test_allowed_places(self):
        text = "\n".join([
            "The setting is `bw—x` in the admin.",
            "```",
            "error — timeout",
            "```",
            "> Jannis wrote: it works — mostly.",
            "— Is it live? he asked.",
            "Hyphens in members-only stay.",
        ])
        self.assertIsNone(decide(self.humanized(), tool_input={"text": text}))

    def test_second_dash_in_direct_speech_line_denies(self):
        reason = decide(self.humanized(), tool_input={"text": "— Is it live? — he asked."})
        self.assertTrue(reason.startswith(rh.DASH_REASON))

    def test_non_message_tool_ignores_dashes(self):
        self.assertIsNone(decide(Transcript(), tool_name="Bash", tool_input={"command": "echo —"}))


class AsCommand(unittest.TestCase):
    def run_hook(self, payload):
        return subprocess.run([sys.executable, "-I", HOOK], input=json.dumps(payload),
                              capture_output=True, text=True, check=True).stdout

    def test_deny_output_shape(self):
        t = Transcript()
        t.user("send")
        path = t.write()
        try:
            out = json.loads(self.run_hook({"tool_name": SLACK, "tool_input": {}, "transcript_path": path}))
        finally:
            os.unlink(path)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PreToolUse")

    def test_allow_prints_nothing(self):
        self.assertEqual(self.run_hook({"tool_name": "Bash", "tool_input": {}}), "")


if __name__ == "__main__":
    unittest.main()
