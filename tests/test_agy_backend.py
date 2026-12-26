"""The agy backend's pure translation over the captured payloads: ACP updates and
transcript steps → the core's neutral events, the job and wake-turn rules, and the
transcript mirror; plus the JSON-RPC client."""

from __future__ import annotations

import asyncio

import pytest
from agy_fakes import ACP, STEPS, FakeAgent, message, text_chunk

from tgforge.plugins.agent.session import (
    BlockDone,
    JobEnded,
    JobStarted,
    MessageDone,
    StepStart,
    TextDelta,
    ThoughtDelta,
    Title,
    ToolEnd,
    ToolStart,
    TurnState,
    Usage,
    apply,
    last_text,
)
from tgforge.plugins.agy import backend
from tgforge.plugins.agy.acp import AcpClient, AcpError


def _events(state, *messages):
    out = []
    for msg in messages:
        out += backend.update_events(state, msg["params"]["update"])
    return out


def test_chunks_stream_and_a_kind_switch_closes_the_block():
    state = backend.StreamState()
    events = _events(
        state,
        text_chunk("agent_thought_chunk", "think "),
        text_chunk("agent_thought_chunk", "more"),
        text_chunk("agent_message_chunk", "answer"),
    )
    assert events == [
        ThoughtDelta("think "),
        ThoughtDelta("more"),
        BlockDone("thinking"),
        MessageDone(),
        TextDelta("answer"),
    ]
    assert backend.close_block(state) == [BlockDone("text"), MessageDone()]
    assert backend.close_block(state) == []


def test_the_reducer_builds_the_timeline_and_the_answer_from_the_events():
    state, turn = backend.StreamState(), TurnState()
    for event in _events(
        state,
        text_chunk("agent_thought_chunk", "THINK"),
        message("tool_call_in_progress"),
        text_chunk("agent_message_chunk", "ANSWER"),
    ) + backend.close_block(state):
        apply(turn, event)
    assert turn.timeline == [
        ("thinking", "THINK"),
        ("tool", "🔧 run_command: Run probe sleep command"),  # the call's toolSummary
        ("text", "ANSWER"),
    ]
    assert last_text(turn) == "ANSWER"


def test_a_tool_call_starts_once_and_its_end_closes_it():
    state = backend.StreamState()
    tool_id = ACP["job_tool_call"]["params"]["update"]["toolCallId"]
    started = _events(state, message("job_tool_call"), message("job_tool_call_pending"))
    assert [type(e) for e in started] == [ToolStart]
    assert started[0].id == tool_id and started[0].name == "run_command"
    assert _events(state, message("job_tool_call_completed")) == [ToolEnd(tool_id, "completed", "")]
    assert _events(state, message("job_tool_call_completed")) == []  # ended once


def test_a_run_command_still_running_at_turn_end_is_a_job_and_its_end_wakes():
    state = backend.StreamState()
    tool_id = ACP["job_tool_call"]["params"]["update"]["toolCallId"]
    _events(state, message("job_tool_call"), message("tool_call_in_progress", toolCallId="x"))
    _events(state, message("job_tool_call_completed", toolCallId="x"))
    assert backend.running_jobs(state) == [JobStarted(tool_id, "Start background sleep command")]
    assert backend.running_jobs(state) == []  # a job once
    backend.forget_ended(state)
    assert set(state.tools) == {tool_id}
    assert _events(state, message("job_tool_call_completed")) == [
        ToolEnd(tool_id, "completed", ""),
        JobEnded(tool_id, "✓"),
    ]
    backend.forget_ended(state)  # the next turn's end: the ended job's entry goes too
    assert state.tools == {}


def test_a_failed_job_ends_with_a_cross():
    state = backend.StreamState()
    _events(state, message("job_tool_call"))
    backend.running_jobs(state)
    tool_id = ACP["job_tool_call"]["params"]["update"]["toolCallId"]
    assert JobEnded(tool_id, "✗") in _events(
        state, message("tool_call_failed_denied", toolCallId=tool_id)
    )


def test_a_denied_tool_ends_failed_with_the_denial():
    state = backend.StreamState()
    update = ACP["tool_call_failed_denied"]["params"]["update"]
    state.denied.add(update["toolCallId"])
    _events(state, message("tool_call_in_progress", toolCallId=update["toolCallId"]))
    end = _events(state, message("tool_call_failed_denied"))
    command = "sleep 6; echo hello-probe"  # the call the in-progress update started
    assert end == [ToolEnd(update["toolCallId"], "failed", backend.DENIED, command)]
    turn = TurnState()
    apply(turn, ToolStart(update["toolCallId"], "run_command", update["rawInput"]))
    apply(turn, end[0])
    assert turn.timeline == [
        ("tool", f"🔧 run_command: touch c7-file && ls -l c7-file\n✗ {backend.DENIED}")
    ]


def _chunk(text, step_id, kind="agent_message_chunk_step"):
    return message(kind, content={"type": "text", "text": text}, messageId=step_id)


def test_a_new_message_id_closes_the_block_so_two_steps_never_merge():
    state = backend.StreamState()
    events = _events(
        state, _chunk("STARTED", "step-3"), _chunk(" more", "step-3"), _chunk("REPORT", "step-5")
    )
    assert events == [
        TextDelta("STARTED"),
        TextDelta(" more"),
        BlockDone("text"),
        MessageDone(),
        TextDelta("REPORT"),
    ]
    assert state.step == 5


def test_a_chunk_without_a_message_id_streams_as_before():
    """agy 1.5.x sends none: the block runs on whatever its step, nothing is dropped,
    even once a step is settled."""
    state = backend.StreamState()
    state.settled_step = 9
    events = _events(
        state,
        _chunk("a", "step-12"),
        text_chunk("agent_message_chunk", "b"),
        text_chunk("agent_message_chunk", "c"),
    )
    assert events == [TextDelta("a"), TextDelta("b"), TextDelta("c")]
    fresh = backend.StreamState()
    assert _events(fresh, text_chunk("agent_message_chunk", "x")) == [TextDelta("x")]


def test_a_chunk_of_a_settled_step_is_dropped():
    state = backend.StreamState()
    state.settled_step = 5
    assert _events(state, _chunk("late", "step-3")) == []
    assert _events(state, _chunk("late", "step-5")) == []
    assert _events(state, _chunk("thought", "step-1", "agent_thought_chunk_step")) == []
    assert state.live is None  # a dropped chunk opens no block
    assert _events(state, _chunk("next", "step-6")) == [TextDelta("next")]


def test_a_settle_and_a_wake_end_mark_their_step_settled():
    state = backend.StreamState()
    _events(state, _chunk("STAR", "step-3"))
    events = backend.answer_block(state, 3, "STARTED")
    assert events == [BlockDone("text", "STARTED"), MessageDone()]  # the live block, whole
    assert state.live is None and state.settled_step == 3
    other = backend.StreamState()
    _events(other, _chunk("narration", "step-1"))
    assert backend.answer_block(other, 3, "STARTED") == [
        BlockDone("text"),
        MessageDone(),
        BlockDone("text", "STARTED"),
        MessageDone(),
    ]
    backend.end_step(other, 7)
    backend.end_step(other, 5)
    assert other.settled_step == 7


def test_the_answer_block_is_the_turns_answer_in_the_timeline():
    state, turn = backend.StreamState(), TurnState()
    for event in _events(
        state, _chunk("narration", "step-1"), message("held_job_tool_call")
    ) + backend.answer_block(state, 3, "STARTED"):
        apply(turn, event)
    assert [kind for kind, _ in turn.timeline] == ["text", "tool", "text"]
    assert last_text(turn) == "STARTED" and turn.preview_parts == []


def test_a_held_answer_is_an_answer_step_with_a_background_command_running():
    state = backend.StreamState()
    answer, with_tools = STEPS["held_planner_answer"], STEPS["held_planner_tool_calls"]
    assert not backend.held_answer(answer, state)  # nothing runs
    _events(state, message("held_job_tool_call"))
    assert not backend.held_answer(answer, state)  # ACP says running; the transcript has not
    backend.note_background_task(state)
    assert backend.held_answer(answer, state)
    assert not backend.held_answer({**answer, "tool_calls": with_tools["tool_calls"]}, state)
    assert not backend.held_answer({**answer, "content": "  "}, state)
    assert not backend.held_answer(STEPS["system_task_finished"], state)
    assert not backend.held_answer(STEPS["generic_error_denied"], state)
    _events(state, message("held_job_completed"))
    assert not backend.held_answer(answer, state)  # the command ended: the reply ends it


def test_only_a_background_task_step_marks_a_command_background():
    running, done = STEPS["generic_running"], {**STEPS["generic_running"], "status": "DONE"}
    assert backend.is_background_task(running)
    assert not backend.is_background_task(done)  # a finished tool step
    assert not backend.is_background_task({**running, "content": "Created At: x\nOther"})
    assert not backend.is_background_task(STEPS["timer_running"])  # a timer is no command
    assert not backend.is_background_task(STEPS["cron_running"])  # nor a recurring schedule
    assert not backend.is_background_task(STEPS["subagent_started"])
    assert not backend.is_background_task(STEPS["planner_final"])


def test_a_background_task_step_marks_the_oldest_running_command_or_waits_for_it():
    state = backend.StreamState()
    _events(
        state,
        message("held_job_tool_call", toolCallId="a"),
        message("held_job_tool_call", toolCallId="b"),
    )
    backend.note_background_task(state)
    assert [state.tools[k]["background"] for k in "ab"] == [True, False]
    backend.note_background_task(state)
    assert [state.tools[k]["background"] for k in "ab"] == [True, True]
    backend.note_background_task(state)  # none left: ACP lags the transcript
    assert state.pending_background == [None]
    _events(state, message("held_job_tool_call", toolCallId="c"))
    assert state.tools["c"]["background"] and state.pending_background == []
    _events(state, message("tool_call_in_progress", toolCallId="d"))  # another command
    backend.note_background_task(state)
    assert state.tools["d"]["background"] and state.pending_background == []
    backend.note_background_task(state)
    _events(state, message("tool_call_in_progress", toolCallId="e", name="view_file"))
    assert not state.tools["e"]["background"] and state.pending_background == [None]
    backend.forget_ended(state)
    assert state.pending_background == []  # a turn's end drops what no command claimed
    ended = backend.StreamState()
    _events(ended, message("held_job_tool_call"), message("held_job_completed"))
    backend.note_background_task(ended)  # the only command ended: it is not the one
    assert not ended.tools["call_6"]["background"] and ended.pending_background == [None]


def _call(tool_id, command):
    raw = {"CommandLine": command, "WaitMsBeforeAsync": 500, "toolSummary": f"Run {tool_id}"}
    return message("held_job_tool_call", toolCallId=tool_id, rawInput=raw, args=raw, title=command)


def test_the_task_step_names_its_command():
    assert backend.task_command(STEPS["generic_running"]) == "sleep 8; echo bg-1"
    multi = {**STEPS["generic_running"]}
    multi["content"] = multi["content"].replace("sleep 8; echo bg-1", "set -e\ncd /tmp\nsleep 5")
    assert backend.task_command(multi) == "set -e\ncd /tmp\nsleep 5"
    assert backend.task_command({"content": "Tool is running as a background task"}) is None
    assert backend.task_command(STEPS["planner_final"]) is None


def test_two_calls_in_one_step_the_mark_goes_to_the_command_the_task_names():
    """A synchronous call first, a background one second, the task step names the second:
    the first ending leaves the background command running, and the answer holds."""
    state = backend.StreamState()
    _events(state, _call("sync", "echo sync"), _call("bg", "sleep 25; echo finished"))
    backend.note_background_task(state, "sleep 25; echo finished")
    assert {k: v["background"] for k, v in state.tools.items()} == {"sync": False, "bg": True}
    _events(state, message("held_job_completed", toolCallId="sync"))
    assert backend.held_answer(STEPS["held_planner_answer"], state)
    assert state.pending_background == []  # an exact match leaves nothing to wait for


def test_the_mark_goes_to_the_named_command_whatever_the_order_of_calls():
    state = backend.StreamState()
    _events(state, _call("first", "sleep 25; echo finished"), _call("second", "echo other"))
    backend.note_background_task(state, "echo other")
    assert [state.tools[k]["background"] for k in ("first", "second")] == [False, True]
    assert state.pending_background == []


def test_a_pending_task_is_matched_to_the_later_call_by_command_not_by_order():
    state = backend.StreamState()
    backend.note_background_task(state, "sleep 25; echo finished")  # no call yet
    assert state.pending_background == ["sleep 25; echo finished"]
    _events(state, _call("other", "echo other"))  # a different command comes first
    assert not state.tools["other"]["background"]
    assert state.pending_background == ["sleep 25; echo finished"]
    _events(state, _call("named", "sleep 25; echo finished"))
    assert state.tools["named"]["background"] and state.pending_background == []
    assert not state.tools["other"]["background"]


def test_a_description_matching_no_command_falls_back_to_the_oldest():
    state = backend.StreamState()
    _events(state, _call("a", "echo a"), _call("b", "echo b"))
    backend.note_background_task(state, "echo a, spelled differently")
    assert [state.tools[k]["background"] for k in "ab"] == [True, False]  # the oldest
    assert state.pending_background == ["echo a, spelled differently"]  # the named may come
    _events(state, _call("c", "echo a, spelled differently"))
    assert state.tools["c"]["background"] and state.pending_background == []


def test_every_mark_tells_the_window_to_recheck():
    state = backend.StreamState()
    assert not state.marked
    _events(state, _call("a", "echo a"))
    backend.note_background_task(state, "echo a")
    assert state.marked  # a task step marked a running call
    state.marked = False
    backend.note_background_task(state, "echo b")
    assert not state.marked  # nothing marked: it waits
    _events(state, _call("b", "echo b"))
    assert state.marked  # a call started that a task step named first


def test_every_message_of_a_background_task_or_a_subagent_wakes_agy():
    for name in ("still_running", "timer_fired", "cron_fired", "subagent_report", "task_finished"):
        assert backend.wakes_agy(STEPS[f"system_{name}"]), name
    for name in ("system_reminder", "held_planner_answer", "timer_running"):
        assert not backend.wakes_agy(STEPS[name]), name


def test_a_schedule_runs_until_its_call_ends():
    state = backend.StreamState()
    _events(state, message("held_job_tool_call"), message("subagent_tool_call"))
    assert not backend.has_running_schedule(state)
    _events(state, message("cron_tool_call"), message("timer_tool_call"))
    backend.forget_ended(state)  # a turn's end keeps what still runs
    assert backend.has_running_schedule(state)
    _events(state, message("timer_completed"))
    assert backend.has_running_schedule(state)  # the recurring one
    _events(state, message("timer_completed", toolCallId="call_cron", status="failed"))
    assert not backend.has_running_schedule(state)


def test_an_unmarked_command_runs_until_its_mark_or_its_end():
    state = backend.StreamState()
    assert not backend.has_unmarked_command(state)
    _events(state, message("timer_tool_call"), message("subagent_tool_call"))
    assert not backend.has_unmarked_command(state)  # no commands
    _events(state, message("held_job_tool_call"))
    assert backend.has_unmarked_command(state)
    backend.note_background_task(state)
    assert not backend.has_unmarked_command(state)  # shown in the background
    _events(state, message("held_job_tool_call", toolCallId="sync"))
    assert backend.has_unmarked_command(state)
    _events(state, message("held_job_completed", toolCallId="sync"))
    assert not backend.has_unmarked_command(state)


# ── a run_command's line (result 9) ────────────────────────────────

MULTILINE = "\n  set -e\n\ncd /tmp\nsleep 5\n"


def _run_command(command, **extra):
    raw = {"CommandLine": command, "WaitMsBeforeAsync": 500, **extra}
    return message("held_job_tool_call", rawInput=raw, args=raw, title=command)


def _timeline_line(update):
    state, turn = backend.StreamState(), TurnState()
    for event in _events(state, update):
        apply(turn, event)
    return turn.timeline[0][1], state


def test_a_run_command_line_shows_the_calls_summary():
    line, state = _timeline_line(_run_command(MULTILINE, toolSummary="Background sleep"))
    assert line == "🔧 run_command: Background sleep"
    assert state.tools["call_6"]["command"] == MULTILINE  # /kill matches the whole command


def test_a_run_command_line_without_a_summary_shows_the_first_line():
    line, state = _timeline_line(_run_command(MULTILINE))
    assert line == "🔧 run_command: set -e …"  # the first non-empty line, lines dropped
    assert state.tools["call_6"]["command"] == MULTILINE
    assert _timeline_line(_run_command("sleep 5\n"))[0] == "🔧 run_command: sleep 5"
    assert _timeline_line(_run_command("sleep 5; echo hi", toolSummary="  "))[0] == (
        "🔧 run_command: sleep 5; echo hi"
    )


def test_a_file_tools_line_shows_its_path_over_its_summary():
    raw = {"AbsolutePath": "/home/user/notes.txt", "toolSummary": "Read the notes"}
    update = message("held_job_tool_call", name="view_file", rawInput=raw, args=raw)
    assert _timeline_line(update)[0] == "🔧 view_file: /home/user/notes.txt"


FILE_TEXT = "# Plan\n\nline one\nline two\n" * 50


def _call_line(name, **raw):
    return _timeline_line(message("held_job_tool_call", name=name, rawInput=raw, args=raw))[0]


def test_a_file_write_or_edit_shows_its_path_never_its_content():
    """A write's or an edit's line never carries the file's text."""
    path = "/home/user/work/plan.md"
    cases = [
        ("write_file", {"Content": FILE_TEXT, "Overwrite": True, "Path": path}),
        (
            "write_to_file",
            {
                "ArtifactMetadata": '{"Summary": "x"}',
                "CodeContent": FILE_TEXT,
                "Description": "Write the plan",
                "Overwrite": False,
                "TargetFile": path,
                "toolAction": "Writing plan.md",
                "toolSummary": "Write plan.md",
            },
        ),
        ("edit_file", {"Edits": [{"Target": FILE_TEXT, "Replacement": "y"}], "Path": path}),
        ("edit_file", {"Path": path, "Replacement": FILE_TEXT, "Target": FILE_TEXT}),
        (
            "replace_file_content",
            {
                "AllowMultiple": False,
                "Description": "Fix the plan",
                "EndLine": 74,
                "Instruction": "Fix it",
                "ReplacementContent": FILE_TEXT,
                "StartLine": 32,
                "TargetContent": FILE_TEXT,
                "TargetFile": path,
                "toolAction": "Editing plan.md",
                "toolSummary": "Fix plan.md",
            },
        ),
    ]
    for name, raw in cases:
        assert _call_line(name, **raw) == f"🔧 {name}: {path}", name
    assert _call_line("list_dir", DirectoryPath="/home/user/work") == (
        "🔧 list_dir: /home/user/work"
    )


def test_a_call_with_no_file_shows_its_summary():
    raw = {"Query": "def main", "SearchPath": "/home/user/work", "toolSummary": "Find main"}
    assert _call_line("grep_search", **raw) == "🔧 grep_search: Find main"


def test_a_call_with_no_file_and_no_summary_shows_its_short_fields():
    assert _call_line("send_message", Message=FILE_TEXT, Recipient="reviewer") == (
        "🔧 send_message: reviewer"
    )
    assert _call_line("invoke_subagent", Prompt=FILE_TEXT, Role="tester", TypeName="general") == (
        "🔧 invoke_subagent: general · tester"
    )
    raw = {"Arguments": {"text": FILE_TEXT}, "ServerName": "docs", "ToolName": "search"}
    assert _call_line("call_mcp_tool", **raw) == "🔧 call_mcp_tool: docs · search"
    assert _call_line("schedule", DurationSeconds=300, Prompt=FILE_TEXT) == "🔧 schedule: 300"
    assert _call_line("schedule", CronExpression="*/5 * * * *", Prompt=FILE_TEXT) == (
        "🔧 schedule: */5 * * * *"
    )


def test_a_call_with_nothing_short_shows_its_name_alone():
    assert _call_line("new_tool", Body=FILE_TEXT) == "🔧 new_tool"
    assert _call_line("schedule", Prompt=FILE_TEXT, IsDaemon=True) == "🔧 schedule"
    assert _call_line("ask_question", questions=[{"title": "Which?"}]) == "🔧 ask_question"


def test_the_mirror_shows_a_file_write_by_its_path():
    import json

    path = "/home/user/work/plan.md"
    args = {"Content": json.dumps(FILE_TEXT), "Overwrite": "true", "Path": json.dumps(path)}
    step = {**STEPS["planner_tool_calls"], "tool_calls": [{"name": "write_file", "args": args}]}
    assert backend.mirror_parse(json.dumps(step) + "\n")[1] == [f"🔧 write_file: {path}"]


SKILL_PATH = "/home/user/work/.agents/skills/plan/SKILL.md"


def _read_call(name, **raw):
    return message("held_job_tool_call", name=name, rawInput=raw, args=raw, title=name)


def test_a_skill_file_read_shows_as_a_skill_line():
    """agy has no skill tool: a slash command makes it read the skill file."""
    for name, key in (("read_file", "Path"), ("view_file", "AbsolutePath")):
        line, state = _timeline_line(_read_call(name, **{key: SKILL_PATH}))
        assert line == "⚡ Skill: plan", name
        assert state.tools["call_6"]["name"] == name  # the entry keeps the call's own name
    extra = {"AbsolutePath": SKILL_PATH, "toolAction": "Viewing file", "toolSummary": "Read plan"}
    assert _timeline_line(_read_call("view_file", **extra))[0] == "⚡ Skill: plan"
    assert _timeline_line(_read_call("view_file", AbsolutePath="skills/plan/SKILL.md"))[0] == (
        "⚡ Skill: plan"
    )


def test_any_other_read_keeps_its_line():
    other = "/home/user/work/notes/SKILL.md"
    assert (
        _timeline_line(_read_call("view_file", AbsolutePath=other))[0] == f"🔧 view_file: {other}"
    )
    elsewhere = "/home/user/work/skills/plan/README.md"
    assert (
        _timeline_line(_read_call("read_file", Path=elsewhere))[0] == f"🔧 read_file: {elsewhere}"
    )
    assert _timeline_line(_read_call("view_file", AbsolutePath=SKILL_PATH + ".bak"))[0].startswith(
        "🔧"
    )
    assert (
        _timeline_line(_read_call("list_dir", Path=SKILL_PATH))[0] == f"🔧 list_dir: {SKILL_PATH}"
    )
    assert _timeline_line(_read_call("read_file"))[0] == "🔧 read_file"


def test_a_permission_request_for_a_skill_read_is_unchanged():
    params = {
        "toolCall": {"name": "read_file", "rawInput": {"Path": SKILL_PATH}},
        "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
    }
    assert backend.permission_event("1", params)[0].tool == f"🔧 read_file: {SKILL_PATH}"


def test_the_mirror_shows_a_skill_read_as_a_skill_line():
    import json

    def calls(name, args):
        step = {**STEPS["planner_tool_calls"], "tool_calls": [{"name": name, "args": args}]}
        return backend.mirror_parse(json.dumps(step) + "\n")[1]

    assert calls("read_file", {"Path": json.dumps(SKILL_PATH)}) == ["⚡ Skill: plan"]
    assert calls(
        "view_file", {"AbsolutePath": json.dumps(SKILL_PATH), "toolSummary": json.dumps("x")}
    ) == ["⚡ Skill: plan"]
    other = "/home/user/work/main.py"
    assert calls("view_file", {"AbsolutePath": json.dumps(other)}) == [f"🔧 view_file: {other}"]


def test_a_permission_request_keeps_the_whole_command():
    params = {
        "toolCall": {
            "name": "run_command",
            "rawInput": {"CommandLine": "set -e\ncd /tmp\nsleep 5"},
        },
        "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
    }
    event, _ask = backend.permission_event("1", params)
    assert event.tool == "🔧 run_command: set -e cd /tmp sleep 5"


def test_the_mirror_shows_the_same_run_command_line():
    import json

    def calls(args):
        step = {
            **STEPS["planner_tool_calls"],
            "tool_calls": [{"name": "run_command", "args": args}],
        }
        return backend.mirror_parse(json.dumps(step) + "\n")[1]

    encoded = json.dumps("set -e\ncd /tmp\nsleep 5")
    assert calls({"CommandLine": encoded}) == ["🔧 run_command: set -e …"]
    assert calls({"CommandLine": encoded, "toolSummary": json.dumps("Wait a bit")}) == [
        "🔧 run_command: Wait a bit"
    ]
    other = {
        **STEPS["planner_tool_calls"],
        "tool_calls": [{"name": "view_file", "args": {"AbsolutePath": json.dumps("/tmp/a.txt")}}],
    }
    assert backend.mirror_parse(json.dumps(other) + "\n")[1] == ["🔧 view_file: /tmp/a.txt"]


def test_usage_and_title_updates():
    state = backend.StreamState()
    assert _events(state, message("usage_update")) == [Usage(context_used=0, context_size=1048576)]
    assert _events(state, message("session_info_update")) == [Title("Run Command and Reply")]
    assert _events(state, message("user_message_chunk")) == []


def test_the_wake_turn_end_marker():
    assert backend.wake_end(STEPS["planner_final"]) == "end_turn"
    assert backend.wake_end(STEPS["planner_tool_calls"]) is None
    assert backend.wake_end(STEPS["system_task_finished"]) is None
    assert backend.wake_end(STEPS["system_reminder"]) is None
    assert backend.wake_end(STEPS["generic_running"]) is None
    assert backend.wake_end(STEPS["generic_error_denied"]) == "error"
    assert backend.wake_end({"type": "ERROR_MESSAGE", "status": "DONE"}) == "error"


def test_a_model_step_carries_its_output_tokens():
    assert backend.step_events(STEPS["planner_tool_calls"]) == [
        StepStart(),
        Usage(output_tokens=41),
    ]
    assert backend.step_events(STEPS["user_input"]) == []
    turn = TurnState()
    for s in (STEPS["planner_tool_calls"], STEPS["planner_final"]):
        for event in backend.step_events(s):
            apply(turn, event)
    assert turn.tok_base + turn.tok_latest == 44


def test_the_mirror_reads_the_transcript():
    import json

    raw = "\n".join(
        json.dumps(STEPS[k]) for k in ("user_input", "planner_tool_calls", "generic_running")
    )
    texts, tools, images, in_flight = backend.mirror_parse(raw + "\n")
    assert texts[0].startswith("[user] Start the shell command `sleep 8; echo bg-1`")
    assert tools == ["🔧 run_command: Background echo command"]  # decoded args, toolSummary
    assert images == [] and in_flight
    texts, _, _, in_flight = backend.mirror_parse(json.dumps(STEPS["planner_final"]) + "\n")
    assert texts == ["[cli] started 1"] and not in_flight


def test_parse_steps_skips_a_partial_line():
    assert backend.parse_steps('{"type": "X"}\nnot json\n') == [{"type": "X"}]


# ── the JSON-RPC client ────────────────────────────────────────────


class _Handler:
    def __init__(self):
        self.seen = []

    async def on_reply(self, request_id, method, result, error):
        self.seen.append(("reply", request_id, method, result, error))

    async def on_notification(self, method, params):
        self.seen.append(("notification", method, params))

    async def on_request(self, request_id, method, params):
        self.seen.append(("request", request_id, method))


def test_the_client_pairs_replies_routes_notifications_and_answers_requests():
    async def scenario():
        agent, handler = FakeAgent(), _Handler()
        client = AcpClient(agent.stdout, agent.stdin, handler)
        reader = asyncio.create_task(client.run())
        result = await client.request("initialize", {"protocolVersion": 1})
        assert result == ACP["initialize_result"]["result"]
        assert agent.received[0] == {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": 1},
        }
        agent.send(message("usage_update"))
        agent.send(ACP["request_permission"])
        prompt_id, reply = await client.send_request("session/prompt", {}, wait=False)
        assert reply is None and prompt_id == "2"
        agent.send({"jsonrpc": "2.0", "id": 2, "result": {"stopReason": "end_turn"}})
        await client.respond("1", {"outcome": {"outcome": "cancelled"}})
        agent.exit()
        await reader
        kinds = [s[0] for s in handler.seen]
        assert kinds == ["reply", "notification", "request", "reply"]
        assert handler.seen[-1] == (
            "reply",
            "2",
            "session/prompt",
            {"stopReason": "end_turn"},
            None,
        )
        assert agent.received[-1] == {
            "jsonrpc": "2.0",
            "id": "1",
            "result": {"outcome": {"outcome": "cancelled"}},
        }

    asyncio.run(scenario())


def test_an_error_reply_raises_and_a_closed_stream_fails_the_waiting():
    async def scenario():
        agent = FakeAgent()
        client = AcpClient(agent.stdout, agent.stdin, _Handler())
        reader = asyncio.create_task(client.run())
        _id, reply = await client.send_request("session/new", {})  # answered from the capture
        await reply
        _id, pending = await client.send_request("session/prompt", {})
        agent.send({"jsonrpc": "2.0", "id": 2, "error": {"code": -32603, "message": "boom"}})
        _id, last = await client.send_request("x/y", {})
        with pytest.raises(AcpError, match="boom"):
            await asyncio.wait_for(pending, 1)
        agent.exit()
        await reader
        with pytest.raises(AcpError, match="ended"):
            await last

    asyncio.run(scenario())
