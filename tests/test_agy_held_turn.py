"""agy 1.6 holds a prompt's reply until every background command it started ends: the
window settles a turn at the transcript's answer step instead, over the measured orders
(one prompt with a `sleep 25`, and a second prompt sent while the command runs; the
fixtures `held_*`, `agent_*_chunk_step`, `held_planner_*` copy the captured payloads).
The agy 1.5.x order (the reply while the command runs) is `test_agy_window.py`'s.
It holds the reply for a timer, a recurring schedule and a subagent too: there the answer
step settles the turn once the reply did not come (the fixtures `timer_*`, `cron_*`,
`subagent_*`, `system_*` copy one captured run of each)."""

from __future__ import annotations

import asyncio
import time

import pytest
from agy_fakes import (
    ACP,
    client,
    fast_transcript,
    message,
    settle,
    step,
    window,
    write_steps,
)
from claude_fakes import THREAD, screen, texts

from tgforge.plugins.agent import window as agent_window
from tgforge.plugins.agy import backend
from tgforge.plugins.agy import driver as agy_driver

JOB = ACP["held_job_tool_call"]["params"]["update"]["toolCallId"]
ANSWER = "STARTED\n[[suggest]] wait | stop"
REPORT = "The background command finished with exit code 0."


def _user(c, text):
    mid = c.bot._id()
    c.bot.created.append((mid, int(THREAD), text))
    return mid


def _input(text, index):
    return step("user_input", step_index=index, content=f"<USER_REQUEST>\n{text}\n</USER_REQUEST>")


def _task(command="sleep 25; echo finished", index=2):
    """The transcript's background-task step for `command` (the fixture names another)."""
    running = step("generic_running", step_index=index)
    running["content"] = running["content"].replace("sleep 8; echo bg-1", command)
    return running


def _chunk(text, step_id):
    return message(
        "agent_message_chunk_step", content={"type": "text", "text": text}, messageId=step_id
    )


def _reply(agent, prompt_index, name="held_prompt_reply", **result):
    msg = {**ACP[name], "id": agent.prompt_ids()[prompt_index]}
    if result:
        msg["result"] = {**msg["result"], **result}
    agent.send(msg)


def _summaries(c):
    return [x for x in texts(c) if "↓" in x.splitlines()[0]]


async def _start(c, t, text="start it", answer=ANSWER, settled=True):
    """The one-prompt log's order: the prompt, its `USER_INPUT` step, the thought and the
    `run_command` (step 1 writes 257 tokens, step 2 the running background task), the
    answer step (12 tokens) with its chunk; agy holds the reply."""
    await t.submit(text, reply_to=_user(c, text))
    agent = t.agents[-1]
    write_steps(t, _input(text, 0))
    agent.send(message("agent_thought_chunk_step"))
    agent.send(message("held_job_tool_call"))
    write_steps(t, step("held_planner_tool_calls"), _task())
    await settle(c, t, rounds=8)
    assert t.turn_open  # no answer step yet
    if settled:
        agent.send(_chunk(answer, "step-3"))
        write_steps(t, step("held_planner_answer", content=answer))
        await settle(c, t, rounds=8)
    return agent


def test_a_turn_settles_at_its_answer_step_while_its_command_runs(tmp_path, monkeypatch):
    """Result 2: the answer with its buttons, the running command as a panel row, the
    count the transcript steps' sum (257 + 12), no live-card leftover, the process kept."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        assert not t.turn_open and not t.busy and t.prompts == []
        assert t.settled_prompts == {str(agent.prompt_ids()[0])}
        assert t.background_tasks[JOB]["done"] is None  # the panel row
        assert any(x.startswith("background ·") for x in texts(c))
        assert agent.returncode is None  # the job runs in it
        shown = [x for x in texts(c) if not x.startswith("background ·")]
        assert shown[-1] == "STARTED"  # the answer, below the summary, markers gone
        assert c.buttons == ["wait", "stop"]
        summary = _summaries(c)[-1]
        assert summary.startswith("🔧 1 · ") and "↓ 269" in summary.splitlines()[0]
        assert not any("[[suggest]]" in x for x in texts(c))
        await t.on_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("reply_first", [False, True])
def test_the_job_end_wakes_a_turn_and_the_held_reply_changes_nothing(
    tmp_path, monkeypatch, reply_first
):
    """Result 3: the job's end opens a wake turn that ends at its answer step; the held
    prompt's reply, before or after that step, adds no tokens, folds nothing and ends
    nothing; the process lives until both the turn and the reply are done."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        agent.send(message("held_job_completed"))
        await settle(c, t)
        assert t.background_tasks[JOB]["done"] == "✓"
        assert t.turn_open and t.turn.prompt_id is None  # the wake turn
        write_steps(t, step("system_task_finished", step_index=4))
        agent.send(_chunk(REPORT[:20], "step-5"))
        await settle(c, t)
        assert t.turn_open  # no answer step yet
        before = len(texts(c))
        if reply_first:
            _reply(agent, 0)
            await settle(c, t)
            assert t.turn_open and len(texts(c)) == before  # the reply ended nothing
            assert agent.returncode is None and t.settled_prompts == set()
        write_steps(t, step("held_planner_report", content=REPORT))
        await settle(c, t, rounds=8)
        assert not t.turn_open
        assert REPORT in texts(c)
        if reply_first:
            assert agent.returncode is not None  # idle at the wake turn's end
        else:
            assert agent.returncode is None and t.settled_prompts  # waits for the reply
            count = len(texts(c))
            _reply(agent, 0)
            await settle(c, t)
            assert len(texts(c)) == count and not t.turn_open
            assert agent.returncode is not None  # idle on the reply
        assert "↓ 53 " in _summaries(c)[-1].splitlines()[0] + " "  # the wake's own step
        await t.on_close()

    asyncio.run(scenario())


def test_a_message_after_the_settle_opens_its_own_turn(tmp_path, monkeypatch):
    """Result 4, the fold log's order: turn 1 settles at step 3 before any chunk; a
    message sent then runs as its own prompted turn; agy's early reply to the held prompt
    adds no tokens and folds nothing; the late step-3 chunk opens nothing and joins no
    text; turn 2 settles at its own answer step; the report is a wake turn."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t, answer="STARTED", settled=False)
        write_steps(t, step("held_planner_answer", content="STARTED", output_tokens=19))
        await settle(c, t, rounds=8)
        assert not t.turn_open and "STARTED" in texts(c)
        first_card = t.turn.card_id
        later = _user(c, "Reply with exactly one word: PONG.")
        await t.submit("Reply with exactly one word: PONG.", reply_to=later)
        await settle(c, t)
        assert (
            t.turn_open
            and t.turn.card_id != first_card
            and not [e for e in t.pending_writes if not e["is_initiator"]]
        )
        assert len(agent.prompt_ids()) == 2 and t.prompts == [str(agent.prompt_ids()[1])]
        _reply(agent, 0, "held_prompt_reply_early")
        await settle(c, t)
        assert t.turn_open and t.turn.tok_base + t.turn.tok_latest == 0  # no tokens
        assert t.prompts == [str(agent.prompt_ids()[1])]  # nothing folded or ended
        agent.send(_chunk("STARTED", "step-3"))  # the late chunk of the settled step
        await settle(c, t)
        assert "".join(t.turn.preview_parts) == "" and t.stream.live is None
        write_steps(
            t,
            _input("Reply with exactly one word: PONG.", 4),
            step("held_planner_answer", step_index=5, content="PONG", output_tokens=25),
        )
        await settle(c, t, rounds=8)
        assert not t.turn_open and "PONG" in texts(c)
        assert any("↓ 25" in x.splitlines()[0] for x in _summaries(c))
        agent.send(_chunk("\n\nPONG", "step-5"))
        await settle(c, t)
        assert not t.turn_open  # a settled step's chunk opens no turn
        agent.send(message("held_job_completed"))
        await settle(c, t)
        assert t.turn_open and t.turn.prompt_id is None  # the report: a wake turn
        write_steps(
            t,
            step("system_task_finished", step_index=6),
            step("held_planner_report", step_index=7, content=REPORT, output_tokens=136),
        )
        await settle(c, t, rounds=8)
        assert not t.turn_open and REPORT in texts(c)
        assert agent.returncode is None  # the second held reply is still to come
        _reply(agent, 1)
        await settle(c, t)
        assert agent.returncode is not None
        assert texts(c).count("PONG") == 1 and texts(c).count("STARTED") == 1
        await t.on_close()

    asyncio.run(scenario())


def test_an_earlier_turns_answer_step_never_settles_a_newer_turn(tmp_path, monkeypatch):
    """The newest prompt's `USER_INPUT` step must be read first: a late answer step of
    the earlier turn (the command still running) leaves the new turn open."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        await t.submit("next", reply_to=_user(c, "next"))
        await settle(c, t)
        write_steps(t, step("held_planner_answer", step_index=3, content="LATE"))
        await settle(c, t, rounds=8)
        assert t.turn_open and "LATE" not in texts(c)
        write_steps(t, _input("next", 4), step("held_planner_answer", step_index=5, content="NEXT"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and "NEXT" in texts(c)
        assert agent.returncode is None
        await t.on_close()

    asyncio.run(scenario())


def test_only_an_answer_step_with_a_command_running_settles(tmp_path, monkeypatch):
    """A narration step that goes on to a tool call, an answer step once the command has
    ended, and an answer step with no text each leave the turn to its reply."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t, settled=False)
        write_steps(
            t, step("held_planner_tool_calls", step_index=3, content="narration", output_tokens=5)
        )
        write_steps(t, step("held_planner_answer", step_index=4, content="  "))
        await settle(c, t, rounds=8)
        assert t.turn_open  # a tool call follows / nothing to show
        agent.send(message("held_job_completed"))  # the command ended: agy replies itself
        write_steps(t, step("held_planner_answer", step_index=5, content="DONE"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.prompts  # no command running: only the reply ends it
        _reply(agent, 0, "held_prompt_reply_early")
        await settle(c, t)
        assert not t.turn_open and t.settled_prompts == set()
        await t.on_close()

    asyncio.run(scenario())


def test_the_process_waits_for_every_settled_reply(tmp_path, monkeypatch):
    """Two settled prompts: the wake turn ends, the first reply leaves the process alive
    (the second prompt is still held), the second ends it."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        await t.submit("next", reply_to=_user(c, "next"))
        write_steps(t, _input("next", 4), step("held_planner_answer", step_index=5, content="NEXT"))
        await settle(c, t, rounds=8)
        assert len(t.settled_prompts) == 2 and not t.turn_open
        agent.send(message("held_job_completed"))
        await settle(c, t)
        write_steps(t, step("held_planner_report", step_index=7, content=REPORT))
        await settle(c, t, rounds=8)
        assert not t.turn_open and agent.returncode is None
        _reply(agent, 0, "held_prompt_reply_early")
        await settle(c, t)
        assert agent.returncode is None and len(t.settled_prompts) == 1
        _reply(agent, 1)
        await settle(c, t)
        assert agent.returncode is not None and t.settled_prompts == set()
        await t.on_close()

    asyncio.run(scenario())


def test_a_settled_reply_with_the_job_still_running_keeps_the_process(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        _reply(agent, 0, "held_prompt_reply_early")
        await settle(c, t)
        assert t.settled_prompts == set() and not t.turn_open
        assert agent.returncode is None and t.background_tasks[JOB]["done"] is None
        await t.on_close()

    asyncio.run(scenario())


def test_a_prompt_queued_when_the_answer_step_comes_is_folded_not_run_next(tmp_path, monkeypatch):
    """A message sent just before the answer step (its `USER_INPUT` step is read, agy's
    early reply to the first prompt not yet): it joined the turn — its ack goes and no
    second turn opens for it."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await _start(c, t, settled=False)
        await t.submit("and also", reply_to=_user(c, "and also"))
        await settle(c, t)
        ack = t.pending_writes[-1]["bubble_id"]
        assert not t.pending_writes[-1]["is_initiator"] and ack is not None
        write_steps(
            t, _input("and also", 2), step("held_planner_answer", step_index=3, content="BOTH")
        )
        await settle(c, t, rounds=8)
        assert not t.turn_open and not t.busy and t.pending_writes == []
        assert ack in c.bot.deleted and "BOTH" in texts(c)
        assert len(t.settled_prompts) == 2 and t.prompts == []
        await t.on_close()

    asyncio.run(scenario())


def test_an_answer_step_never_settles_a_turn_already_ending(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await _start(c, t, settled=False)
        t.turn.ending = True  # another end of this turn is running
        write_steps(t, step("held_planner_answer", content="X"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.settled_prompts == set() and t.prompts
        t.turn.ending = False
        await t.on_close()

    asyncio.run(scenario())


def test_the_held_replys_tokens_never_reach_the_next_turns_count(tmp_path, monkeypatch):
    """The held prompt's early reply (210 tokens) arrives while the next prompt's turn
    runs; that turn, ended by its own reply (25), counts 25 — not 235."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        await t.submit("next", reply_to=_user(c, "next"))
        agent.send(message("held_job_completed"))  # the command ended: this turn is reply-ended
        _reply(agent, 0, "held_prompt_reply_early")
        await settle(c, t)
        agent.send(_chunk("NEXT", "step-6"))
        _reply(agent, 1, "held_prompt_reply_early", usage={"outputTokens": 25})
        await settle(c, t)
        assert not t.turn_open and "NEXT" in texts(c)
        summary = _summaries(c)[-1].splitlines()[0]
        assert " · ↓ 25 " in summary + " " and "↓ 235" not in summary
        await t.on_close()

    asyncio.run(scenario())


def test_a_settled_reply_closes_the_request_agy_still_shows(tmp_path, monkeypatch):
    """agy closes its requests with any prompt reply, the held one included: a request
    the post-job wake turn raised reads `closed by agy` and is never answered."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        agent.send(message("held_job_completed"))
        await settle(c, t)
        agent.send(message("permission_request"))
        await settle(c, t)
        assert t.requests and t.turn_open
        _reply(agent, 0)
        await settle(c, t)
        assert not t.asks and any("closed by agy" in x for x in texts(c))
        assert await t.backend_answer("1", None) is False
        await t.on_close()

    asyncio.run(scenario())


def test_a_wake_the_notice_opened_counts_its_steps_for_a_prompt_that_folds_in(
    tmp_path, monkeypatch
):
    """The notice's wake turn takes the job-end wake's token rule: its own steps (9)
    count from the transcript, a prompt folded into it adds its reply's (2): 11."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        write_steps(
            t,
            step("system_still_running"),
            step("held_planner_tool_calls", step_index=7, output_tokens=9),
        )
        await settle(c, t, rounds=8)
        assert t.turn_open
        await t.submit("also", reply_to=_user(c, "also"))
        await settle(c, t)
        write_steps(t, _input("also", 8))
        await settle(c, t, rounds=8)
        _reply(agent, 1, "held_prompt_reply_early", usage={"outputTokens": 2})
        await settle(c, t)
        assert not t.turn_open
        assert "↓ 11 " in _summaries(c)[-1].splitlines()[0] + " "
        await t.on_close()

    asyncio.run(scenario())


# ── agy's 300 s notice ─────────────────────────────────────────────


def test_the_still_running_notice_wakes_a_turn_that_ends_at_its_answer_step(tmp_path, monkeypatch):
    """Result 6: the `SYSTEM_MESSAGE` opens a wake turn from the transcript; its answer
    step ends it though that answer's chunk comes after; the late chunk opens nothing."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        assert not t.turn_open
        write_steps(t, step("system_still_running"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.turn.prompt_id is None  # opened by the step alone
        write_steps(
            t, step("held_planner_report", step_index=7, content="still waiting", output_tokens=9)
        )
        await settle(c, t, rounds=8)
        assert not t.turn_open and "still waiting" in texts(c)
        agent.send(_chunk("still waiting", "step-7"))
        await settle(c, t)
        assert not t.turn_open  # the late chunk opened no turn
        assert agent.returncode is None and t.background_tasks[JOB]["done"] is None
        await t.on_close()

    asyncio.run(scenario())


def test_the_still_running_notice_joins_the_turn_its_updates_opened(tmp_path, monkeypatch):
    """The other order: agy's thought and text open the wake turn first; the notice step
    read after adds no second turn, and the answer step ends it."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        agent.send(message("agent_thought_chunk_step", messageId="step-7"))
        await settle(c, t)
        assert t.turn_open
        card = t.turn.card_id
        write_steps(t, step("system_still_running"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.turn.card_id == card
        write_steps(t, step("held_planner_report", step_index=8, content="still waiting"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c).count("still waiting") == 1
        await t.on_close()

    asyncio.run(scenario())


def test_a_system_step_nothing_sent_opens_no_turn(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await _start(c, t)
        write_steps(t, step("system_reminder"))
        await settle(c, t, rounds=8)
        assert not t.turn_open
        await t.on_close()

    asyncio.run(scenario())


# ── /cancel ────────────────────────────────────────────────────────


def test_cancel_in_a_wake_turn_with_a_held_prompt_ends_it_and_the_cancelled_reply_adds_nothing(
    tmp_path, monkeypatch
):
    """Result 7: the wake turn ends at once as cancelled; agy's `cancelled` reply to the
    held prompt then changes nothing (the process, idle, ends on it)."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        agent.send(message("held_job_completed"))
        await settle(c, t)
        assert t.turn_open and not t.prompts
        await t.cancel(None)
        await settle(c, t)
        assert agent.requests("session/cancel") and not t.turn_open and not t.busy
        assert "(cancelled)" in texts(c)
        assert agent.returncode is None  # the settled prompt's reply is still to come
        before = len(texts(c))
        _reply(agent, 0, "prompt_reply_cancelled")
        await settle(c, t)
        assert len(texts(c)) == before and not t.turn_open
        assert agent.returncode is not None
        await t.on_close()

    asyncio.run(scenario())


def test_what_a_cancel_stops_opens_no_turn_until_the_next_prompt(tmp_path, monkeypatch):
    """The captured order: a timer woke agy while a command ran; the cancel stops the
    command, whose end agy reports twice. Its row ends, no turn opens for it or for a late
    chunk or message; after the next prompt a message wakes agy again."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        write_steps(t, step("system_timer_fired"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.background_tasks[JOB]["done"] is None
        await t.cancel(None)
        for _ in range(2):
            agent.send(message("held_job_completed", status="failed"))
            await settle(c, t)
        assert t.background_tasks[JOB]["done"] == "✗"
        agent.send(_chunk("an essay", "step-5"))
        write_steps(t, step("system_task_finished", step_index=6))
        await settle(c, t, rounds=8)
        assert not t.turn_open and not t.busy and "(cancelled)" in texts(c)
        assert agent.returncode is None  # the settled prompt's reply is still to come
        await t.submit("next", reply_to=_user(c, "next"))
        _reply_never_came(monkeypatch)
        write_steps(t, _input("next", 7), step("held_planner_answer", step_index=8, content="NEXT"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and "NEXT" in texts(c)
        write_steps(t, step("system_timer_fired", step_index=9))
        await settle(c, t, rounds=8)
        assert t.turn_open
        await t.on_close()

    asyncio.run(scenario())


def test_a_prompt_held_behind_a_request_runs_after_the_cancel(tmp_path, monkeypatch):
    """It reaches agy after the cancel, so what it starts wakes agy as ever."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("first", reply_to=_user(c, "first"))
        agent = t.agents[-1]
        write_steps(t, _input("first", 0))
        agent.send(message("permission_request"))
        await settle(c, t)
        await t.submit("second", reply_to=_user(c, "second"))
        assert t.requests and len(agent.prompt_ids()) == 1  # held
        await t.cancel(None)
        await settle(c, t)
        _reply(agent, 0, "prompt_reply_cancelled")
        await settle(c, t)
        assert len(agent.prompt_ids()) == 2
        _reply_never_came(monkeypatch)
        write_steps(
            t, _input("second", 2), step("held_planner_answer", step_index=3, content="SECOND")
        )
        await settle(c, t, rounds=8)
        assert not t.turn_open and "SECOND" in texts(c)
        write_steps(t, step("system_timer_fired"))
        await settle(c, t, rounds=8)
        assert t.turn_open
        await t.on_close()

    asyncio.run(scenario())


def test_what_agy_sends_before_its_cancelled_reply_still_shows(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("essay", reply_to=_user(c, "essay"))
        agent = t.agents[-1]
        await t.cancel(None)
        agent.send(_chunk("PARTIAL", "step-1"))
        _reply(agent, 0, "prompt_reply_cancelled")
        await settle(c, t, rounds=8)
        assert not t.turn_open and any("PARTIAL" in x for x in texts(c))
        await t.on_close()

    asyncio.run(scenario())


def test_a_cancelled_turn_counts_the_steps_not_read_yet(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("hi", reply_to=_user(c, "hi"))
        await settle(c, t)
        write_steps(t, _input("hi", 0), step("held_planner_tool_calls", output_tokens=41))
        await t.on_reply(t.prompts[0], "session/prompt", {"stopReason": "cancelled"}, None)
        await settle(c, t)
        assert not t.turn_open
        assert any("↓ 41 " in x.splitlines()[0] + " " for x in _summaries(c))
        await t.on_close()

    asyncio.run(scenario())


def test_cancel_with_only_a_job_running_says_there_is_no_turn(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        await t.cancel(None)
        await settle(c, t)
        assert any("no running turn to cancel" in x for x in texts(c))
        assert agent.requests("session/cancel") == []
        await t.on_close()

    asyncio.run(scenario())


# ── the process ending while a prompt is held ──────────────────────


def test_a_process_exit_clears_the_settled_prompts_and_the_next_process_settles_again(
    tmp_path, monkeypatch
):
    """After the exit nothing of the old process is held; a prompt on the next process
    replays the held-answer steps and settles (the step counts restart at 0)."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        assert t.settled_prompts and t.input_steps == 1 and t.prompts_sent == 1
        agent.exit()
        await settle(c, t, rounds=8)
        assert t.settled_prompts == set() and t.prompts == []
        assert t.input_steps == 0 and t.prompts_sent == 0
        assert t.background_tasks[JOB]["done"] == "◼"
        second = await _start(c, t, text="again", answer="STARTED AGAIN")
        assert second is not agent and len(t.agents) == 2
        assert not t.turn_open and not t.busy
        assert t.settled_prompts == {str(second.prompt_ids()[0])}
        assert t.input_steps == 1 and t.prompts_sent == 1
        assert "STARTED AGAIN" in texts(c) and t.background_tasks[JOB]["done"] is None
        assert second.returncode is None  # its job runs in it
        await t.on_close()

    asyncio.run(scenario())


def test_a_process_exit_drops_the_steps_still_queued(tmp_path, monkeypatch):
    """A step read and not handled when the process ends never reaches the next one's
    turns."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        monkeypatch.setattr(agy_driver, "TRANSCRIPT_POLL", 60.0)
        await settle(c, t)  # the loop sleeps until the exit
        write_steps(t, step("system_timer_fired"))
        t._read_transcript()
        assert len(t.steps) == 1
        agent.exit()
        await settle(c, t, rounds=8)
        assert not t.steps and not t.turn_open
        await t.on_close()

    asyncio.run(scenario())


# ── a command ACP and the transcript do not both show in the background ──


def test_a_synchronous_command_whose_end_update_lags_does_not_settle(tmp_path, monkeypatch):
    """The answer step is read before the `completed` update of a command that never ran in
    the background (no background task step): the reply ends the turn as it always did,
    and the late end opens no wake turn."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("run it", reply_to=_user(c, "run it"))
        agent = t.agents[-1]
        write_steps(t, _input("run it", 0))
        agent.send(message("held_job_tool_call"))
        write_steps(t, step("held_planner_tool_calls"))
        write_steps(t, step("held_planner_answer", content="DONE"))  # before the end update
        await settle(c, t, rounds=8)
        assert t.turn_open and t.prompts and t.settled_prompts == set()
        assert "DONE" not in texts(c)
        agent.send(message("held_job_completed"))
        agent.send(_chunk("DONE", "step-3"))
        _reply(agent, 0, "prompt_reply_end_turn")
        await settle(c, t, rounds=8)
        assert not t.turn_open and "DONE" in texts(c) and t.background_tasks == {}
        assert agent.returncode is not None  # idle: no job, no held prompt
        assert sum("DONE" in x for x in texts(c)) == 1
        await t.on_close()

    asyncio.run(scenario())


def _call(tool_id, command):
    raw = {"CommandLine": command, "WaitMsBeforeAsync": 500, "toolSummary": f"Run {tool_id}"}
    return message("held_job_tool_call", toolCallId=tool_id, rawInput=raw, args=raw, title=command)


def test_a_synchronous_and_a_background_call_in_one_step_settle_on_the_background_one(
    tmp_path, monkeypatch
):
    """One model step starts `echo sync` and the background `sleep 25`; the task step
    names the second; the first ends after it is read: the answer still settles, and
    the panel row is the background command."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("run both", reply_to=_user(c, "run both"))
        agent = t.agents[-1]
        write_steps(t, _input("run both", 0))
        agent.send(_call("sync", "echo sync"))
        agent.send(_call("bg", "sleep 25; echo finished"))
        write_steps(t, step("held_planner_tool_calls"), _task())
        await settle(c, t, rounds=8)
        agent.send(message("held_job_completed", toolCallId="sync"))
        await settle(c, t)
        write_steps(t, step("held_planner_answer", content="STARTED"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and "STARTED" in texts(c)
        assert [k for k, v in t.background_tasks.items() if v["done"] is None] == ["bg"]
        assert t.settled_prompts == {str(agent.prompt_ids()[0])}
        await t.on_close()

    asyncio.run(scenario())


def test_an_answer_step_read_before_the_tool_call_settles_when_it_and_its_task_come(
    tmp_path, monkeypatch
):
    """ACP lags the transcript: the answer step is read first, then the tool call (no
    background mark yet), then the task step: the turn settles when the mark lands."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("start it", reply_to=_user(c, "start it"))
        agent = t.agents[-1]
        write_steps(t, _input("start it", 0), step("held_planner_answer", content="STARTED"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.answer_candidate is not None  # no command is known
        agent.send(message("held_job_tool_call"))
        await settle(c, t)
        assert t.turn_open  # known, not yet shown running in the background
        write_steps(t, _task())
        await settle(c, t, rounds=8)
        assert not t.turn_open and "STARTED" in texts(c) and t.answer_candidate is None
        assert t.background_tasks[JOB]["done"] is None
        await t.on_close()

    asyncio.run(scenario())


def test_an_answer_step_read_before_the_task_and_the_call_settles_on_the_call(
    tmp_path, monkeypatch
):
    """The task step is read after the answer step, still before any call: the call to
    arrive with the named command takes the mark and the turn settles."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("start it", reply_to=_user(c, "start it"))
        agent = t.agents[-1]
        write_steps(t, _input("start it", 0), step("held_planner_answer", content="STARTED"))
        write_steps(t, _task())
        await settle(c, t, rounds=8)
        assert t.turn_open and t.stream.pending_background == ["sleep 25; echo finished"]
        agent.send(_call("other", "echo other"))  # not the named command
        await settle(c, t)
        assert t.turn_open
        agent.send(message("held_job_tool_call"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and "STARTED" in texts(c)
        assert not t.stream.tools["other"]["background"]  # it did not take the mark
        assert t.stream.tools[JOB]["background"] and t.background_tasks[JOB]["done"] is None
        await t.on_close()

    asyncio.run(scenario())


def test_a_newer_step_supersedes_the_kept_answer_step(tmp_path, monkeypatch):
    """The turn went on after the kept answer step (a tool call step follows): the mark
    that lands later never settles on the stale step; the newer answer does."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("start it", reply_to=_user(c, "start it"))
        agent = t.agents[-1]
        write_steps(t, _input("start it", 0), step("held_planner_answer", content="OLD"))
        await settle(c, t, rounds=8)
        assert t.answer_candidate is not None
        write_steps(t, step("held_planner_tool_calls", step_index=4))
        await settle(c, t, rounds=8)
        assert t.answer_candidate is None  # superseded
        agent.send(message("held_job_tool_call"))
        write_steps(t, _task(index=5))
        await settle(c, t, rounds=8)
        assert t.turn_open and "OLD" not in texts(c)  # the mark settled nothing
        write_steps(t, step("held_planner_answer", step_index=6, content="NEW"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and "NEW" in texts(c) and "OLD" not in texts(c)
        await t.on_close()

    asyncio.run(scenario())


def test_the_kept_answer_step_goes_with_its_turn_and_its_prompt(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("first", reply_to=_user(c, "first"))
        agent = t.agents[-1]
        agent.send(message("held_job_tool_call"))  # running, never shown in the background:
        # the turn's end makes it a job, so the process (and its state) outlives the turn
        write_steps(t, _input("first", 0), step("held_planner_answer", content="ONE"))
        await settle(c, t, rounds=8)
        assert t.answer_candidate is not None
        await t.submit("second", reply_to=_user(c, "second"))  # a newer prompt
        assert t.answer_candidate is None
        write_steps(
            t, _input("second", 4), step("held_planner_answer", step_index=5, content="TWO")
        )
        await settle(c, t, rounds=8)
        assert t.answer_candidate is not None
        _reply(agent, 0, "prompt_reply_end_turn")
        _reply(agent, 1, "prompt_reply_end_turn")
        await settle(c, t)
        assert not t.turn_open and t.answer_candidate is None  # the turn's end
        assert agent.returncode is None  # not the process teardown that cleared it
        await t.on_close()

    asyncio.run(scenario())


def test_a_mark_whose_command_has_ended_settles_nothing(tmp_path, monkeypatch):
    """The window rechecks the kept answer step only while a background command runs: a
    command marked and then ended (before the recheck) is no reason to settle."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("start it", reply_to=_user(c, "start it"))
        write_steps(t, _input("start it", 0), step("held_planner_answer", content="STARTED"))
        await settle(c, t, rounds=8)
        assert t.answer_candidate is not None

        # one synchronous stretch: nothing else runs between these and the recheck
        async def acp(name):
            for event in backend.update_events(t.stream, message(name)["params"]["update"]):
                await t._backend_event(event)

        await acp("held_job_tool_call")
        backend.note_background_task(t.stream, "sleep 25; echo finished")  # marked ...
        await acp("held_job_completed")  # ... and ended before the recheck
        assert t.stream.marked and not backend.has_running_command(t.stream)
        await t._recheck_answer()
        assert t.turn_open and t.settled_prompts == set() and t.answer_candidate is not None
        await t.on_close()

    asyncio.run(scenario())


def test_a_turn_already_ending_is_not_settled_by_a_late_mark(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("start it", reply_to=_user(c, "start it"))
        write_steps(t, _input("start it", 0), step("held_planner_answer", content="STARTED"))
        await settle(c, t, rounds=8)
        t.turn.ending = True  # another end of this turn is running
        for event in backend.update_events(
            t.stream, message("held_job_tool_call")["params"]["update"]
        ):
            await t._backend_event(event)
        backend.note_background_task(t.stream, "sleep 25; echo finished")
        await t._recheck_answer()
        assert t.turn_open and t.settled_prompts == set() and t.prompts
        t.turn.ending = False
        await t.on_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("schedule", ["timer_running", "cron_running"])
def test_a_timer_task_step_does_not_make_a_command_background(tmp_path, monkeypatch, schedule):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("run it", reply_to=_user(c, "run it"))
        agent = t.agents[-1]
        write_steps(t, _input("run it", 0))
        agent.send(message("held_job_tool_call"))
        write_steps(t, step("held_planner_tool_calls"), step(schedule), step("held_planner_answer"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.settled_prompts == set()
        assert not t.stream.tools[JOB]["background"] and t.stream.pending_background == []
        await t.on_close()

    asyncio.run(scenario())


def test_a_background_task_step_read_before_its_tool_call_still_settles(tmp_path, monkeypatch):
    """ACP lags the transcript: the task step is read first, the tool call arrives, then
    the answer step: the command counts as running in the background."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("start it", reply_to=_user(c, "start it"))
        agent = t.agents[-1]
        write_steps(t, _input("start it", 0), step("held_planner_tool_calls"))
        write_steps(t, _task())
        await settle(c, t, rounds=8)
        agent.send(message("held_job_tool_call"))
        await settle(c, t)
        write_steps(t, step("held_planner_answer", content="STARTED"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and t.background_tasks[JOB]["done"] is None
        assert t.settled_prompts == {str(agent.prompt_ids()[0])} and "STARTED" in texts(c)
        await t.on_close()

    asyncio.run(scenario())


def test_the_screen_keeps_one_answer_per_turn(tmp_path, monkeypatch):
    """The streamed chunks and the transcript's step are one answer, never two."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await _start(c, t)
        assert sum("STARTED" in x for _mid, x in screen(c)) == 1
        await t.on_close()

    asyncio.run(scenario())


# ── a timer, a recurring schedule, a subagent: no command holds the reply ──

# what holds the reply → its ACP updates, its transcript step, its message when it wakes agy
HOLDERS = {
    "timer": (["timer_tool_call"], "timer_running", "system_timer_fired"),
    "cron": (["cron_tool_call"], "cron_running", "system_cron_fired"),
    "subagent": (
        ["subagent_tool_call", "subagent_completed"],
        "subagent_started",
        "system_subagent_report",
    ),
}


def _reply_never_came(monkeypatch):
    """The wait for the reply is over: an answer step that stands settles at the next poll."""
    monkeypatch.setattr(agy_driver, "ANSWER_SETTLE", 0.0)


async def _start_holder(c, t, holder="timer", text="set it", answer=ANSWER):
    """The captured order: the prompt's step, the call, its step, the answer (12 tokens)."""
    await t.submit(text, reply_to=_user(c, text))
    agent = t.agents[-1]
    updates, running, _wake = HOLDERS[holder]
    write_steps(t, _input(text, 0))
    for name in updates:
        agent.send(message(name))
    write_steps(t, step("timer_planner_tool_calls"), step(running))
    agent.send(_chunk(answer, "step-3"))
    write_steps(t, step("held_planner_answer", content=answer))
    await settle(c, t, rounds=8)
    return agent


@pytest.mark.parametrize("holder", HOLDERS)
def test_an_answer_settles_when_its_reply_does_not_come(tmp_path, monkeypatch, holder):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t, holder)
        assert t.turn_open and t.prompts and not c.buttons  # the reply may still come
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        assert not t.turn_open and not t.busy and t.prompts == []
        assert t.settled_prompts == {str(agent.prompt_ids()[0])}
        assert texts(c)[-1] == "STARTED" and c.buttons == ["wait", "stop"]
        assert not any("[[suggest]]" in x for x in texts(c))
        assert "↓ 150" in _summaries(c)[-1].splitlines()[0]  # the steps' sum: 138 + 12
        assert t.background_tasks == {}  # no command: no panel row
        assert agent.returncode is None  # the holder runs in it
        await t.on_close()

    asyncio.run(scenario())


def test_each_message_while_a_timer_runs_gets_its_own_finalized_answer(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t)
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        first_card = t.turn.card_id
        await t.submit("status?", reply_to=_user(c, "status?"))
        _reply(agent, 0, "held_prompt_reply_early")  # agy answers the older prompt at once
        await settle(c, t)
        assert t.turn_open and t.turn.card_id != first_card
        write_steps(t, _input("status?", 4))
        write_steps(t, step("held_planner_answer", step_index=5, content="HELLO"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "HELLO"
        assert texts(c).count("STARTED") == 1
        assert t.settled_prompts == {str(agent.prompt_ids()[1])} and agent.returncode is None
        await t.on_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("chunk_first", [False, True])
@pytest.mark.parametrize("holder", HOLDERS)
def test_what_held_the_reply_wakes_a_turn_of_its_own(tmp_path, monkeypatch, holder, chunk_first):
    """Its message opens the turn, or agy's text when that comes first; the answer step
    ends it in both orders, and a chunk after that step opens nothing."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t, holder)
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        assert not t.turn_open
        if holder == "timer":
            agent.send(message("timer_completed"))
            await settle(c, t)
            assert not t.turn_open  # its end update alone opens none
        if chunk_first:
            agent.send(_chunk("FIRED", "step-5"))
            await settle(c, t)
            assert t.turn_open
        write_steps(t, step(HOLDERS[holder][2]))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.turn.prompt_id is None
        write_steps(t, step("held_planner_answer", step_index=5, content="FIRED"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "FIRED"
        agent.send(_chunk("FIRED", "step-5"))
        await settle(c, t)
        assert not t.turn_open and texts(c).count("FIRED") == 1
        assert agent.returncode is None
        if holder == "cron":  # it runs until it is cancelled
            agent.send(message("timer_completed", toolCallId="call_cron"))
        _reply(agent, 0)  # nothing is left running: agy's reply comes, the process ends
        await settle(c, t)
        assert agent.returncode is not None and texts(c).count("FIRED") == 1
        await t.on_close()

    asyncio.run(scenario())


def test_a_timer_set_again_wakes_a_turn_each_time(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t)
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        agent.send(message("timer_completed"))
        write_steps(t, step("system_timer_fired"))
        agent.send(message("timer_tool_call", toolCallId="again"))
        write_steps(
            t,
            step("timer_planner_tool_calls", step_index=5),
            step("timer_running", step_index=6),
            step("held_planner_answer", step_index=7, content="REARMED"),
        )
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "REARMED" and agent.returncode is None
        agent.send(message("timer_completed", toolCallId="again"))
        write_steps(
            t,
            step("system_timer_fired", step_index=8),
            step("held_planner_answer", step_index=9, content="FIRED"),
        )
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "FIRED"
        await t.on_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("woken_by", ["system_timer_fired", "system_task_finished"])
def test_a_message_settles_the_answer_still_waiting_for_its_reply(tmp_path, monkeypatch, woken_by):
    """agy went on, so the answer before the message is complete: each answer is finalized
    as its own, and the reply changes nothing."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t)
        assert t.turn_open and t.answer_candidate is not None
        write_steps(t, step(woken_by))
        await settle(c, t, rounds=8)
        assert "STARTED" in texts(c) and c.buttons == ["wait", "stop"]
        assert t.settled_prompts == {str(agent.prompt_ids()[0])}
        assert t.turn_open and t.turn.prompt_id is None  # the message's own turn
        agent.send(_chunk("FIRED", "step-5"))
        write_steps(t, step("held_planner_answer", step_index=5, content="FIRED"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "FIRED"
        agent.send(message("timer_completed"))
        _reply(agent, 0)
        await settle(c, t)
        assert texts(c).count("STARTED") == 1 and texts(c).count("FIRED") == 1
        assert agent.returncode is not None
        await t.on_close()

    asyncio.run(scenario())


def test_a_reply_that_lands_while_a_message_settles_the_answer(tmp_path, monkeypatch):
    """With the prompt's reply in, only the queued message keeps the process: it lives on
    and the message opens its turn."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t)
        agent.send(message("timer_completed"))
        await settle(c, t)
        assert t.turn_open and t.answer_candidate is not None
        settling, finalize = asyncio.Event(), t._finalize_turn

        async def slow_finalize(*args, **kwargs):
            await settling.wait()
            await finalize(*args, **kwargs)

        t._finalize_turn = slow_finalize
        write_steps(t, step("system_timer_fired"))
        await settle(c, t)
        assert t.turn_open and t.turn.ending and t.settled_prompts
        _reply(agent, 0)
        await settle(c, t)
        assert t.settled_prompts == set()
        settling.set()
        await settle(c, t, rounds=8)
        assert "STARTED" in texts(c)
        assert agent.returncode is None and t.turn_open and t.turn.prompt_id is None
        await t.on_close()

    asyncio.run(scenario())


def test_a_queue_emptied_while_an_answer_settles_leaves_the_reader_running(tmp_path, monkeypatch):
    """Another turn opens and is cancelled before the settle returns: its end takes the
    queued message, and the reader goes on to the next one."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t, "cron")
        settle_turn = t._settle_held_turn

        async def settle_and_cancel(answer):
            await settle_turn(answer)
            agent.send(_chunk("early text", "step-5"))  # opens agy's own turn
            while not t.turn_open:
                await asyncio.sleep(0)
            await t._close_turn("cancelled")

        t._settle_held_turn = settle_and_cancel
        write_steps(t, step("system_cron_fired"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and not t.steps and "STARTED" in texts(c)
        write_steps(t, step("system_cron_fired", step_index=6))
        await settle(c, t, rounds=8)
        assert not t.transcript_task.done() and t.turn_open
        await t.on_close()

    asyncio.run(scenario())


def test_a_message_behind_a_turn_that_ends_while_an_answer_settles_still_wakes_one(
    tmp_path, monkeypatch
):
    """The next prompt is sent and replied to before the settle returns: its turn takes the
    queued message and its answer, and the second message waits for that turn's end."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t, "cron")
        settle_turn, finalize, sends_done = t._settle_held_turn, t._finalize_turn, asyncio.Event()

        async def slow_finalize(*args, **kwargs):
            await sends_done.wait()
            await finalize(*args, **kwargs)

        async def settle_and_prompt(answer):
            await settle_turn(answer)
            t._finalize_turn = slow_finalize
            await t.submit("more", reply_to=_user(c, "more"))
            _reply(agent, 1)
            while not (t.turn_open and t.turn.ending):
                await asyncio.sleep(0)

        t._settle_held_turn = settle_and_prompt
        write_steps(
            t,
            step("system_cron_fired", step_index=5),
            step("held_planner_answer", step_index=6, content="FIRED"),
            step("system_cron_fired", step_index=7),
        )
        await settle(c, t, rounds=8)
        assert t.turn.ending and [s["step_index"] for s, _ in t.steps] == [7]
        sends_done.set()
        await settle(c, t, rounds=8)
        assert t.turn_open and t.turn.prompt_id is None
        await t.on_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("waiting", ["held_job_tool_call", "permission_request"])
def test_a_message_settles_nothing_while_a_request_or_a_command_is_open(
    tmp_path, monkeypatch, waiting
):
    """The turn's end would close the request, or make a job of a synchronous command: agy
    goes on in the same turn, and the older answer step is stale."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t)
        agent.send(message(waiting))
        await settle(c, t)
        write_steps(t, step("system_timer_fired"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.prompts and t.settled_prompts == set()
        assert t.answer_candidate is None and t.background_tasks == {}
        await t.on_close()

    asyncio.run(scenario())


# ── a message that wakes agy, read together with the steps around it ──


@pytest.mark.parametrize("chunk_first", [False, True])
@pytest.mark.parametrize("woken_by", ["system_timer_fired", "system_task_finished"])
def test_a_message_read_with_the_wake_turns_answer_wakes_the_next_turn(
    tmp_path, monkeypatch, woken_by, chunk_first
):
    """One poll reads a wake turn's answer step and the next message: each answer ends a
    turn of its own, with its own steps' tokens."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t, "cron")
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        write_steps(t, step("system_cron_fired"))
        await settle(c, t, rounds=8)
        write_steps(
            t,
            step("held_planner_answer", step_index=5, content="FIRST", output_tokens=7),
            step(woken_by, step_index=6),
        )
        await settle(c, t, rounds=8)
        assert t.turn_open and "FIRST" in texts(c)  # the next turn
        if chunk_first:
            agent.send(_chunk("SECOND", "step-7"))
            await settle(c, t)
        write_steps(
            t, step("held_planner_answer", step_index=7, content="SECOND", output_tokens=30)
        )
        await settle(c, t, rounds=8)
        agent.send(_chunk("SECOND", "step-7"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "SECOND"
        counts = [x.splitlines()[0] + " " for x in _summaries(c)]
        assert "↓ 7 " in counts[-2] and "↓ 30 " in counts[-1]
        await t.on_close()

    asyncio.run(scenario())


def test_a_timer_message_read_with_the_settling_answer_wakes_a_turn(tmp_path, monkeypatch):
    """A background command and a timer run: the answer settles the turn at once, the
    timer's message read with it opens the next."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t, settled=False)
        agent.send(message("timer_tool_call"))
        await settle(c, t)
        write_steps(
            t, step("held_planner_answer", content="SET"), step("system_timer_fired", step_index=4)
        )
        await settle(c, t, rounds=8)
        assert t.turn_open and "SET" in texts(c)
        write_steps(t, step("held_planner_answer", step_index=5, content="FIRED"))
        await settle(c, t, rounds=8)
        agent.send(_chunk("FIRED", "step-5"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c).count("FIRED") == 1
        await t.on_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["end_turn", "max_tokens"])
@pytest.mark.parametrize("answer_read", [False, True])
def test_a_message_read_at_the_replys_turn_end_wakes_the_next_turn(
    tmp_path, monkeypatch, answer_read, reason
):
    """The reply's own read of the transcript finds a message after the answer step (read
    with it, or at an earlier poll): the process, idle otherwise, lives on and the message
    opens its turn."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("hi", reply_to=_user(c, "hi"))
        agent = t.agents[-1]
        write_steps(t, _input("hi", 0))
        agent.send(_chunk("HELLO", "step-1"))
        await settle(c, t)
        write_steps(t, step("held_planner_answer", step_index=1, content="HELLO"))
        if answer_read:
            await settle(c, t, rounds=8)
            assert t.answer_candidate is not None
        write_steps(t, step("system_timer_fired", step_index=2))
        result = {**ACP["held_prompt_reply"]["result"], "stopReason": reason}
        await t.on_reply(t.prompts[0], "session/prompt", result, None)  # before the next poll
        assert [s["step_index"] for s, _ in t.steps] == [2]
        await settle(c, t, rounds=8)
        assert agent.returncode is None
        assert t.turn_open and t.turn.prompt_id is None and "HELLO" in texts(c)
        write_steps(t, step("held_planner_answer", step_index=3, content="FIRED"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "FIRED"
        assert agent.returncode is not None  # nothing is left
        await t.on_close()

    asyncio.run(scenario())


def test_a_message_read_while_the_turn_is_still_ending_wakes_the_next_turn(tmp_path, monkeypatch):
    """The reply ends the turn, whose last sends take a while; a schedule fires meanwhile."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t, "cron")
        sends_done, finalize = asyncio.Event(), t._finalize_turn

        async def slow_finalize(*args, **kwargs):
            await sends_done.wait()
            await finalize(*args, **kwargs)

        t._finalize_turn = slow_finalize
        _reply(agent, 0)
        await settle(c, t)
        assert t.turn_open and t.turn.ending
        write_steps(t, step("system_cron_fired"))
        await settle(c, t, rounds=8)
        sends_done.set()
        await settle(c, t, rounds=8)
        assert t.turn_open and not t.turn.ending and t.turn.prompt_id is None
        write_steps(t, step("held_planner_answer", step_index=5, content="FIRED"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "FIRED"
        await t.on_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("late_step", [False, True])
def test_a_timers_answer_unread_when_the_job_ends_still_shows(tmp_path, monkeypatch, late_step):
    """The job's end opens the turn before the timer's message and answer are read: they
    end it, and the ended command's own message then wakes the next turn. A step of the
    turn before them ends nothing."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start(c, t)
        if late_step:
            write_steps(t, step("held_planner_answer", step_index=3, content="LATE"))
        write_steps(
            t,
            step("system_timer_fired"),
            step("held_planner_answer", step_index=5, content="FIRED"),
        )
        for event in backend.update_events(
            t.stream, message("held_job_completed")["params"]["update"]
        ):
            await t._backend_event(event)  # before the next poll
        assert t.turn_open and [s["step_index"] for s, _ in t.steps] == [4, 5]
        await settle(c, t, rounds=8)
        assert not t.turn_open and "FIRED" in texts(c) and "LATE" not in texts(c)
        write_steps(t, step("system_task_finished", step_index=6))
        await settle(c, t, rounds=8)
        assert t.turn_open
        write_steps(t, step("held_planner_report", step_index=7, content=REPORT))
        await settle(c, t, rounds=8)
        agent.send(_chunk(REPORT, "step-7"))
        await settle(c, t)
        assert not t.turn_open and texts(c).count(REPORT) == 1
        await t.on_close()

    asyncio.run(scenario())


def test_a_cancel_takes_the_unread_message_with_it(tmp_path, monkeypatch):
    """`session/cancel` ends what agy runs: a message written before it wakes nothing."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await _start_holder(c, t, "cron")
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        write_steps(t, step("system_cron_fired"))
        await settle(c, t, rounds=8)
        assert t.turn_open
        write_steps(
            t,
            step("held_planner_answer", step_index=5, content="FIRST"),
            step("system_timer_fired", step_index=6),
        )
        await t.backend_cancelled()  # before the next poll
        await settle(c, t, rounds=8)
        assert not t.turn_open and not t.steps
        await t.on_close()

    asyncio.run(scenario())


def test_a_lagging_synchronous_command_holds_the_settle_back(tmp_path, monkeypatch):
    """With the wait over, a command ACP shows running and the transcript never showed in
    the background still settles nothing: its late end would wake an empty turn."""
    fast_transcript(monkeypatch, answer_settle=0.0)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("run it", reply_to=_user(c, "run it"))
        agent = t.agents[-1]
        agent.send(message("held_job_tool_call"))
        await settle(c, t)
        write_steps(t, _input("run it", 0), step("held_planner_answer", content="DONE"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.settled_prompts == set() and t.background_tasks == {}
        agent.send(message("held_job_completed"))
        await settle(c, t, rounds=8)
        assert not t.turn_open and texts(c)[-1] == "DONE" and t.background_tasks == {}
        await t.on_close()

    asyncio.run(scenario())


def test_the_wait_counts_from_when_the_step_was_read(tmp_path, monkeypatch):
    """agy was quiet for long before it wrote the answer step: the wait starts there."""
    fast_transcript(monkeypatch, answer_settle=60.0)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("hi", reply_to=_user(c, "hi"))
        await settle(c, t)
        t.last_reader_event = time.monotonic() - 1000
        write_steps(t, _input("hi", 0), step("held_planner_answer", content="HELLO"))
        await settle(c, t, rounds=8)
        assert t.answer_candidate is not None and t.turn_open and t.settled_prompts == set()
        await t.on_close()

    asyncio.run(scenario())


def test_an_answer_waits_two_seconds_for_its_reply():
    assert agy_driver.ANSWER_SETTLE == 2.0  # the tests above set their own


def test_the_reply_is_held_only_after_a_quiet_wait_with_nothing_asked(tmp_path, monkeypatch):
    fast_transcript(monkeypatch, answer_settle=2.0)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("hi", reply_to=_user(c, "hi"))
        now = time.monotonic()
        t.last_reader_event = now - 10
        assert t._reply_held(now - 10)
        assert not t._reply_held(now - 1)  # the step was read a second ago
        t.last_reader_event = now - 1
        assert not t._reply_held(now - 10)  # agy wrote an update a second ago
        t.agents[-1].send(message("permission_request"))  # a subagent may ask, too
        await settle(c, t)
        t.last_reader_event = now - 10
        assert t.requests and not t._reply_held(now - 10)
        await t.on_close()

    asyncio.run(scenario())


# ── the process while agy holds a reply ────────────────────────────


def test_the_idle_release_waits_for_the_held_reply(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)
    monkeypatch.setattr(agent_window, "RELEASE_IDLE_SEC", 0.05)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t)
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        release = asyncio.create_task(t._release_idle())
        await asyncio.sleep(0.3)  # several idle periods
        assert agent.returncode is None and not release.done()
        t.settled_prompts.clear()
        await asyncio.sleep(0.2)
        assert agent.returncode is None and not release.done()  # the timer's call still runs
        agent.send(message("timer_completed"))
        await asyncio.wait_for(release, 5)
        assert agent.returncode is not None
        await t.on_close()

    asyncio.run(scenario())


def test_a_schedule_agy_replies_at_once_for_keeps_the_process_until_it_ends(tmp_path, monkeypatch):
    """A schedule set with `IsDaemon`: the reply comes with the answer, so no held prompt
    shows it; its own running call keeps the process, and each firing is a wake turn."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t, "cron")
        _reply(agent, 0)
        await settle(c, t)
        assert not t.turn_open and t.settled_prompts == set()
        assert agent.returncode is None  # the schedule runs in it
        for index in (4, 6):
            write_steps(t, step("system_cron_fired", step_index=index))
            write_steps(
                t, step("held_planner_answer", step_index=index + 1, content=f"FIRED {index}")
            )
            await settle(c, t, rounds=8)
            assert not t.turn_open and texts(c)[-1] == f"FIRED {index}"
            assert agent.returncode is None
        await t.submit("cancel it", reply_to=_user(c, "cancel it"))
        agent.send(message("timer_completed", toolCallId="call_cron"))  # its call ended
        agent.send(_chunk("CANCELLED", "step-9"))
        _reply(agent, 1)
        await settle(c, t)
        assert not t.turn_open and texts(c)[-1] == "CANCELLED"
        assert agent.returncode is not None  # nothing runs in it any more
        await t.on_close()

    asyncio.run(scenario())


def test_a_skip_switch_waits_for_the_held_reply_and_says_so(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        t.plugin.set_permission_mode("skip")
        agent = await _start_holder(c, t)
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)

        async def menu(*args, **kwargs):
            return "default"

        t.menu = menu
        await t.mode(None)
        await settle(c, t)
        assert agent.returncode is None
        assert [x for x in texts(c) if x.startswith("permission mode →")] == [
            "permission mode → default — this window keeps running skip"
            " until its background work ends"
        ]
        line = await t.status(None)
        assert line.endswith("mode skip (→ default after its background work ends)")
        agent.send(message("timer_completed"))
        _reply(agent, 0)  # the timer is over: the process ends, the next spawn switches
        await settle(c, t)
        assert agent.returncode is not None
        assert (await t.status(None)).endswith("mode default")
        await t.on_close()

    asyncio.run(scenario())


def test_clear_and_an_account_switch_still_end_a_process_with_a_timer(tmp_path, monkeypatch):
    """A fresh session or another account must never go on in the old process."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t)
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        await t.clear(None)
        await settle(c, t)
        assert agent.returncode is not None and t.settled_prompts == set()
        fast_transcript(monkeypatch)
        agent = await _start_holder(c, t, text="again")
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        assert t.settled_prompts and agent.returncode is None
        home = tmp_path / "other"
        home.mkdir()
        t._switch_account(tmp_path, home, str(home))
        await settle(c, t)
        assert agent.returncode is not None and t.settled_prompts == set()
        await t.on_close()

    asyncio.run(scenario())


def test_cancel_and_the_close_question_name_the_work_no_row_shows(tmp_path, monkeypatch):
    """Only a schedule runs: no turn and no job row show it, the two replies say so; once
    its process is gone, neither does."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        agent = await _start_holder(c, t, "cron")
        _reply_never_came(monkeypatch)
        await settle(c, t, rounds=8)
        await t.cancel(None)
        await settle(c, t)
        assert texts(c)[-1] == (
            "no running turn to cancel — agy still has background work; ask agy to cancel it"
        )
        assert t.close_warning() == "This also stops what agy still runs in the background."
        agent.exit()
        await settle(c, t, rounds=8)
        assert t.close_warning() == "" and not t._keeps_process()
        await t.cancel(None)
        await settle(c, t)
        assert texts(c)[-1] == "nothing to cancel — no turn is running"
        await t.on_close()

    asyncio.run(scenario())
