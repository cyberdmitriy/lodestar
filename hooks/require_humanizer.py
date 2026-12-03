#!/usr/bin/env python3
"""PreToolUse hook: text for other people goes through the humanizer skill first.

Claude Code runs this before every tool that sends or stores text people read: ClickUp comments and
chat, Slack messages and drafts, GitLab notes and descriptions, email. It reads the session transcript
and allows the call only when the humanizer skill ran after the last message that was sent. Otherwise
it denies the call and tells Claude why, so Claude runs the humanizer first.

What counts as "humanizer ran": a Skill tool call whose skill name contains "humanizer", or the user
typing a /humanizer command. What counts as "sent": an earlier call of one of these tools that
succeeded. So one humanizer run covers one message, however many turns lie between the run and the
send (draft, humanizer, show, Dmitry's OK, send).

It also denies text with an em dash or en dash used as punctuation (Dmitry, chat 2026-12-03: messages
for people use a dash only for direct speech). Not counted: code (fenced blocks and inline spans),
quoted lines (starting with ">"), and a dash at the start of a line, which marks direct speech.

Limits: it checks that the humanizer ran, not that the text sent is the humanizer's output; a draft
that Dmitry posts by hand never reaches a tool, so no hook sees it. Colons used outside a list are
also against the rule, but times, links and emoji codes make them impossible to tell apart here.
"""

import json
import re
import sys

# Tools that always carry text for people. Matched on the part after the last "__" of an MCP tool
# name (mcp__<server>__<tool>), because the server part differs between machines and connectors.
ALWAYS = {
    # ClickUp
    "clickup_create_comment", "clickup_create_task_comment", "clickup_update_comment",
    "clickup_send_chat_message", "clickup_update_chat_message",
    # Slack
    "slack_send_message", "slack_send_message_draft", "slack_schedule_message",
    "slack_add_list_comment", "slack_update_list_comment",
    # GitLab
    "create_issue_note", "update_issue_note", "create_merge_request_thread",
    "create_merge_request_note", "update_merge_request_note", "create_note", "create_draft_note",
    "update_issue_description_patch",
    # Email
    "send_message", "reply", "forward", "create_draft", "update_draft",
}

# Tools that carry text for people only when one of these fields is set (a task or MR update can
# also just move a status or a label).
WHEN_FIELD = {
    "clickup_create_task": ("description", "markdown_description"),
    "clickup_update_task": ("description", "markdown_description"),
    "create_merge_request": ("description",),
    "update_merge_request": ("description",),
    "create_issue": ("description",),
    "update_issue": ("description",),
}

# MCP servers whose tools only look like the ones above (messages to other Claude sessions).
EXCLUDED_SERVER = re.compile(r"^ccd_")

HUMANIZER_COMMAND = re.compile(r"<command-name>/?[\w:-]*humanizer[\w:-]*</command-name>")

REASON = (
    "Text for other people goes through the humanizer skill first (lodestar rule). "
    "Run the humanizer skill on this exact text now. If that changes the text, show the new text "
    "to the user and wait for an explicit OK before you call this tool again; "
    "if it changes nothing, call the tool again with the same text."
)


DASH = re.compile("[—–]")
FENCED_CODE = re.compile(r"```.*?```", re.S)
INLINE_CODE = re.compile(r"`[^`\n]*`")

DASH_REASON = (
    "Text for other people has no em dash or en dash (lodestar rule: a dash only for direct speech). "
    "Rewrite each sentence below with a period, a comma, \"because\" or \"so\", run the humanizer "
    "skill on the new text, show it to the user and wait for an explicit OK before you call this "
    "tool again. Sentences with a dash: "
)


def strings_in(value):
    """Every string inside a tool input, however deeply nested."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings_in(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings_in(item)


def dash_lines(tool_input):
    """Lines of the text that use an em or en dash as punctuation."""
    found = []
    for text in strings_in(tool_input):
        for line in FENCED_CODE.sub("", text).splitlines():
            rest = line.strip()
            if rest.startswith(">"):
                continue
            rest = INLINE_CODE.sub("", rest)
            if DASH.match(rest):
                rest = rest[1:]
            if DASH.search(rest):
                found.append(line.strip())
    return found


def split_mcp(name):
    """("server", "tool") for mcp__server__tool, else None."""
    if not name.startswith("mcp__"):
        return None
    rest = name[len("mcp__"):]
    if "__" not in rest:
        return None
    server, tool = rest.rsplit("__", 1)
    return server, tool


def is_message_tool(name, tool_input):
    parts = split_mcp(name)
    if not parts:
        return False
    server, tool = parts
    if EXCLUDED_SERVER.search(server):
        return False
    if tool in ALWAYS:
        return True
    fields = WHEN_FIELD.get(tool)
    if fields and isinstance(tool_input, dict):
        return any(tool_input.get(f) for f in fields)
    return False


def load_active_path(transcript_path):
    """The entries of the current conversation branch, oldest first.

    A rewind leaves the abandoned branch in the file, so follow parentUuid back from the newest entry
    instead of reading the file top to bottom."""
    entries = {}
    last = None
    with open(transcript_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            uuid = entry.get("uuid")
            if not uuid or entry.get("isSidechain"):
                continue
            entries[uuid] = entry
            last = uuid
    path = []
    seen = set()
    while last and last in entries and last not in seen:
        seen.add(last)
        path.append(entries[last])
        last = entries[last].get("parentUuid")
    path.reverse()
    return path


def content_items(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def humanized_since_last_send(path):
    """True when a humanizer run comes after the last message that was sent successfully."""
    last_humanizer = -1
    last_send = -1
    send_ids = set()
    for i, entry in enumerate(path):
        for item in content_items(entry):
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "tool_use":
                name = item.get("name", "")
                tool_input = item.get("input") or {}
                if name == "Skill" and "humanizer" in str(tool_input.get("skill", "")):
                    last_humanizer = i
                elif is_message_tool(name, tool_input):
                    send_ids.add(item.get("id"))
            elif kind == "tool_result":
                if item.get("tool_use_id") in send_ids and not item.get("is_error"):
                    last_send = i
            elif kind == "text" and entry.get("type") == "user":
                if HUMANIZER_COMMAND.search(item.get("text") or ""):
                    last_humanizer = i
    return last_humanizer > last_send


def decide(hook_input):
    """None to allow, or the reason to deny."""
    tool_input = hook_input.get("tool_input")
    if not is_message_tool(hook_input.get("tool_name", ""), tool_input):
        return None
    dashes = dash_lines(tool_input)
    if dashes:
        shown = [line if len(line) <= 120 else line[:117] + "..." for line in dashes[:3]]
        return DASH_REASON + " | ".join(shown)
    transcript_path = hook_input.get("transcript_path")
    try:
        path = load_active_path(transcript_path)
    except (OSError, TypeError) as error:
        return f"{REASON} (The hook could not read the session transcript: {error}.)"
    return None if humanized_since_last_send(path) else REASON


def main():
    try:
        hook_input = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(hook_input, dict):
        return 0
    reason = decide(hook_input)
    if reason:
        json.dump({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
