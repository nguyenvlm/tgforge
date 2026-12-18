"""agy 1.6 holds a prompt's reply until every background command it started ends: the
window settles a turn at the transcript's answer step instead, over the measured orders
(one prompt with a `sleep 25`, and a second prompt sent while the command runs; the
fixtures `held_*`, `agent_*_chunk_step`, `held_planner_*` copy the captured payloads).
The agy 1.5.x order (the reply while the command runs) is `test_agy_window.py`'s."""

from __future__ import annotations

import asyncio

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

from tgforge.plugins.agy import backend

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


def test_an_ordinary_notice_step_opens_no_turn(tmp_path, monkeypatch):
    """The exception is the notice alone: a task's finish message (and any other step)
    opens no turn while none runs."""
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await _start(c, t)
        write_steps(t, step("system_task_finished", step_index=4), step("system_reminder"))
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


def test_a_timer_task_step_does_not_make_a_command_background(tmp_path, monkeypatch):
    fast_transcript(monkeypatch)

    async def scenario():
        c = client(tmp_path)
        t = window(c, tmp_path)
        await t.submit("run it", reply_to=_user(c, "run it"))
        agent = t.agents[-1]
        timer = step("generic_running")
        timer["content"] = timer["content"].replace("sleep 8; echo bg-1", "Timer: 20s, Prompt: x")
        write_steps(t, _input("run it", 0))
        agent.send(message("held_job_tool_call"))
        write_steps(t, step("held_planner_tool_calls"), timer, step("held_planner_answer"))
        await settle(c, t, rounds=8)
        assert t.turn_open and t.settled_prompts == set()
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
