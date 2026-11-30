"""What is the Claude window's own in a request: the spawn flag, the tools the window
refuses, a message sent while a request waits, and the events a never-asking mode leaves
(`fixtures/claude_control_requests.jsonl`, captured from Claude Code 2.1.323)."""

from __future__ import annotations

import asyncio
import copy

import pytest
from claude_fakes import FakeProc, assistant_text, client, drain, result, texts, window
from request_fakes import CLAUDE, ClaudeDriver, close, message_with, user_message


def run(tmp_path, scenario):
    async def main():
        d = ClaudeDriver(tmp_path)
        await d.begin()
        try:
            await scenario(d)
        finally:
            await close(d)

    asyncio.run(main())


def test_a_spawn_passes_the_permission_prompt_tool(tmp_path):
    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        spawned = []

        async def spawn(*cmd, **kwargs):
            spawned.append(list(cmd))
            return FakeProc([assistant_text("ok"), result("ok")])

        t.spawn = spawn
        await t.submit("hi")
        await drain(c, t)
        cmd = spawned[0]
        assert cmd[cmd.index("--permission-prompt-tool") + 1] == "stdio"
        assert cmd[cmd.index("--permission-mode") + 1] == "auto"  # the mode keeps its flag
        await t.on_close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "tool", ["EnterPlanMode", "ExitPlanMode", "SendToProject", "SendToProjectContext"]
)
def test_a_tool_the_window_cannot_serve_is_refused_and_never_shown(tmp_path, tool):
    async def scenario(d):
        event = copy.deepcopy(CLAUDE["can_use_tool_exit_plan"])
        event["request"]["tool_name"] = tool
        event["request_id"] = "r-1"
        d.process.feed(event)
        await d.settle()
        assert d.answers() == [
            ("r-1", {"behavior": "deny", "message": "not available in this window"})
        ]
        assert d.c.buttons == [] and d.t.requests == {}

    run(tmp_path, scenario)


def test_an_unknown_control_request_gets_an_error_not_silence(tmp_path):
    async def scenario(d):
        d.process.feed(
            {
                "type": "control_request",
                "request_id": "r-2",
                "request": {"subtype": "hook_callback"},
            }
        )
        await d.settle()
        [(request_id, body)] = d.answers()
        assert request_id == "r-2" and body["subtype"] == "error"

    run(tmp_path, scenario)


def test_a_message_sent_while_a_request_waits_is_queued_and_written_at_once(tmp_path):
    """The CLI keeps the request open and replays the message at its next tool step, as
    for any mid-turn message: the window writes it now, shows `queued ✓`, and the request
    stays answerable."""

    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        await d.t.submit("also this", reply_to=user_message(d.c, "also this"))
        await d.settle()
        users = [m for m in d.process.written() if m.get("type") == "user"]
        assert users[-1]["message"]["content"][0]["text"] == "also this"
        assert "queued ✓" in texts(d.c)
        assert request_id in d.t.requests and d.answers() == []
        want = d.allowed(request_id)
        await d.c.tap("Allow")
        await d.settle()
        assert d.answers() == [want]

    run(tmp_path, scenario)


def test_a_never_asking_mode_leaves_no_request_for_the_window(tmp_path):
    """`dontAsk` denies in the CLI: it only reports a `permission_denied` system event,
    which opens no request and posts nothing."""

    async def scenario(d):
        before = list(texts(d.c))
        d.process.feed(CLAUDE["system_permission_denied"])
        await d.settle()
        assert d.t.requests == {} and d.answers() == []
        assert texts(d.c) == before

    run(tmp_path, scenario)


def test_the_cli_echo_of_an_answer_is_ignored(tmp_path):
    """The CLI sends each `control_response` back on its stdout: the reader drops it."""

    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        await d.c.tap("Allow")
        await d.settle()
        d.process.feed({"type": "control_response", "response": {"request_id": request_id}})
        await d.settle()
        assert d.t.requests == {} and len(d.answers()) == 1
        assert message_with(d, "✅ allowed")

    run(tmp_path, scenario)
