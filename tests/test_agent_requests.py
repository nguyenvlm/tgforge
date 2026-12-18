"""The agent window's requests, against both backends over the captured payloads: a
permission or a question reaches the user as buttons, the pick answers the agent, and the
window works meanwhile (request_fakes: one driver per backend)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramAPIError
from claude_fakes import screen
from request_fakes import DRIVERS, close, message_with, shown, tap_pending

import tgforge.plugins.agy.driver as agy_driver
import tgforge.plugins.claude.driver as claude_driver
from tgforge.plugins.agent.window import AgentTopic
from tgforge.plugins.agy import AgyTopic
from tgforge.plugins.claude import ClaudeTopic

BACKENDS = pytest.mark.parametrize("name", list(DRIVERS))
# the captured questions: the text of each, and each one's choices
QUESTION_TEXT = {"single": ["Favourite colour?"], "two": ["Favourite colour?", "Favourite animal?"]}
QUESTION_CHOICES = {"single": [["Red", "Blue"]], "two": [["Red", "Blue"], ["Cat", "Dog"]]}


def run(name, tmp_path, scenario):
    """Run `scenario(driver)` on a driver with a running turn; the window closes after."""

    async def main():
        driver = DRIVERS[name](tmp_path)
        await driver.begin()
        try:
            await scenario(driver)
        finally:
            await close(driver)

    asyncio.run(main())


def accepted(driver, request_id, kind, labels):
    """What the window writes for a question's picks, in the backend's own shape."""
    if driver.name == "agy":
        content = {
            f"q{n + 1}": str(QUESTION_CHOICES[kind][n].index(label) + 1)
            for n, label in enumerate(labels)
        }
        return request_id, {"action": "accept", "content": content}
    tool_input = driver.t.asks[request_id][1]["input"]
    answers = dict(zip(QUESTION_TEXT[kind], labels, strict=True))
    return request_id, {"behavior": "allow", "updatedInput": {**tool_input, "answers": answers}}


# ── Result 1: a permission request ─────────────────────────────────


@BACKENDS
@pytest.mark.parametrize("option", ["Allow", "Deny"])
def test_a_permission_shows_its_tool_and_a_tap_answers_the_agent(tmp_path, name, option):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        mid = message_with(d, "touch cap-deny.txt")
        assert d.c.buttons == ["Allow", "Deny"]  # the agent's options, no Cancel
        assert d.answers() == []  # nothing is answered before a tap
        want = d.allowed(request_id) if option == "Allow" else d.denied(request_id)
        await d.c.tap(option)
        await d.settle()
        assert d.answers() == [want]
        text = dict(screen(d.c))[mid]
        assert ("✅ allowed" if option == "Allow" else "⛔ denied") in text
        assert "touch cap-deny.txt" in text  # the pick keeps the command in view
        assert (mid, text) in d.c.bot.edits  # rewritten in place: an edit drops the buttons

    run(name, tmp_path, scenario)


@BACKENDS
def test_the_permission_message_names_the_tool(tmp_path, name):
    async def scenario(d):
        d.ask_permission()
        await d.settle()
        text = (
            shown(d)[-1] if "touch" in shown(d)[-1] else next(t for t in shown(d) if "touch" in t)
        )
        assert d.agent in text
        assert "run_command" in text or "Bash" in text

    run(name, tmp_path, scenario)


# ── Result 2: a question ───────────────────────────────────────────


@BACKENDS
def test_a_question_shows_its_choices_and_the_pick_answers_the_agent(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_question("single")
        await d.settle()
        mid = message_with(d, "Favourite colour?")
        assert d.c.buttons == ["Red", "Blue"]
        want = accepted(d, request_id, "single", ["Blue"])
        await d.c.tap("Blue")
        await d.settle()
        assert d.answers() == [want]
        assert "✔ Blue" in dict(screen(d.c))[mid]

    run(name, tmp_path, scenario)


@BACKENDS
def test_two_questions_get_a_message_each_and_one_answer_once_both_are_picked(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_question("two")
        await d.settle()
        colour = message_with(d, "Favourite colour?")
        animal = message_with(d, "Favourite animal?")
        assert colour < animal
        want = accepted(d, request_id, "two", ["Red", "Dog"])
        await tap_pending(d, 1, 1)  # the animal first: Dog
        assert d.answers() == []  # one question is still open
        await tap_pending(d, 0, 0)  # then the colour: Red
        assert d.answers() == [want]
        assert "✔ Red" in dict(screen(d.c))[colour]
        assert "✔ Dog" in dict(screen(d.c))[animal]

    run(name, tmp_path, scenario)


@BACKENDS
def test_a_multi_select_question_is_refused_and_never_shown(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_question("multi")
        await d.settle()
        assert not any("Which fruits?" in text for text in shown(d))
        assert d.c.buttons == []
        if name == "agy":
            error = {"code": -32601, "message": "multi-select not supported; ask in chat"}
            assert d.answers() == [(request_id, error)]
        else:
            deny = {"behavior": "deny", "message": "ask in chat instead"}
            assert d.answers() == [(request_id, deny)]
        assert d.t.requests == {}

    run(name, tmp_path, scenario)


# ── Result 3: one code path in the core ────────────────────────────


@BACKENDS
def test_a_backend_holds_no_prompt_logic_of_its_own(tmp_path, name):
    """Prompt, ordering and settle live in `AgentTopic`: a driver only reports the
    request and writes the answer — it inherits the core's request path unchanged and
    neither asks buttons nor reorders the card."""
    topic = AgyTopic if name == "agy" else ClaudeTopic
    for attr in ("_open_request", "_ask_request", "_close_requests", "_cancel_requests"):
        assert getattr(topic, attr) is getattr(AgentTopic, attr)
    assert topic.backend_answer is not AgentTopic.backend_answer  # the one hook it writes
    source = Path(agy_driver.__file__ if name == "agy" else claude_driver.__file__).read_text()
    for token in ("ask_buttons", "_reorder_holder", "set_buttons", "markup_cleared"):
        assert token not in source


# ── Result 4: no time limit ────────────────────────────────────────


@BACKENDS
def test_a_request_waits_past_the_default_prompt_limit(tmp_path, name, monkeypatch):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        real = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real() + 400)  # past the 300 s limit
        await asyncio.sleep(0.05)
        monkeypatch.setattr(time, "monotonic", real)
        assert d.answers() == [] and request_id in d.t.requests
        assert d.c.buttons == ["Allow", "Deny"]
        want = d.allowed(request_id)
        await d.c.tap("Allow")
        await d.settle()
        assert d.answers() == [want]

    run(name, tmp_path, scenario)


# ── Result 5: the window works while a request waits ───────────────


@BACKENDS
def test_the_reader_keeps_reading_while_a_request_waits(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        d.says("STILL READING")
        await d.settle()
        assert request_id in d.t.requests  # still waiting for its tap
        assert "STILL READING" in d.t._live_view(d.t.turn)  # the reader read on, before any tap
        assert d.answers() == []

    run(name, tmp_path, scenario)


@BACKENDS
def test_the_live_card_never_shows_a_suggest_or_attach_marker(tmp_path, name):
    """The streamed answer's `[[suggest]]` / `[[attach]]` lines — whole, or half
    streamed at the end of the text — are not drawn on the live card."""

    async def scenario(d):
        d.says("The answer.\n[[suggest]] yes | no\n[[attach]] /tmp/report.txt")
        await d.settle()
        card = d.t._live_view(d.t.turn)
        assert "The answer." in card and "[[" not in card
        for streaming in ("[", "[[", "[[sugg", "[[suggest]]", "[[attach]]  ", "[[suggest]] y"):
            d.t.turn.preview_parts = ["More text.\n" + streaming]
            card = d.t._live_view(d.t.turn)
            assert "More text." in card and "[[" not in card and not card.endswith("["), streaming
        for last in ("X", "[1]", "a", "- [ ]"):  # not a marker's start: the line stays
            d.t.turn.preview_parts = ["More text.\n" + last]
            assert d.t._live_view(d.t.turn).rstrip().endswith(last), last
        d.t.turn.preview_parts = ["see [[suggest]] inline and [1] a list"]
        assert "see [[suggest]] inline" in d.t._live_view(d.t.turn)  # not a marker line

    run(name, tmp_path, scenario)


@BACKENDS
def test_a_menu_opened_while_a_request_waits_leaves_it_answerable(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        await d.c.send("/", window="555")  # the button menu opens over the request
        await d.c.pump()
        assert request_id in d.t.requests
        want = d.allowed(request_id)
        await tap_pending(d, 0, 0)  # the request's own Allow, though the menu is newest
        assert d.answers() == [want]

    run(name, tmp_path, scenario)


# ── Result 6: order ────────────────────────────────────────────────


@BACKENDS
def test_the_request_sits_below_the_turns_posts_and_above_the_card_and_the_reply(tmp_path, name):
    async def scenario(d):
        await d.t._send_turn_note("NOTE BEFORE")
        d.ask_permission()
        await d.settle()
        note, request = message_with(d, "NOTE BEFORE"), message_with(d, "touch cap-deny.txt")
        assert note < request < d.t.turn.card_id  # the live card moved below the request
        await d.c.tap("Allow")
        await d.settle()
        d.finish("FINAL ANSWER")
        await d.settle()
        ids = [mid for mid, _text in screen(d.c)]
        assert message_with(d, "FINAL ANSWER") == max(ids)  # the reply is the bottom-most
        assert request < message_with(d, "FINAL ANSWER")

    run(name, tmp_path, scenario)


# ── Result 7: /cancel ──────────────────────────────────────────────


@BACKENDS
@pytest.mark.parametrize("kind", ["permission", "question"])
def test_cancel_settles_a_request_the_agent_closes_during_the_interrupt(tmp_path, name, kind):
    """As captured: the agent closes the waiting request while `/cancel` is still
    interrupting it (Claude: `control_cancel_request` straight after the interrupt; agy:
    the `cancelled` prompt reply). The message still reads cancelled, never `closed by`,
    and the withdrawn request is not answered."""

    async def scenario(d):
        request_id, token = _ask(d, kind)
        await d.settle()
        mid = message_with(d, token)
        await d.t.cancel(None)
        await d.settle()
        assert d.interrupts() == 1
        text = dict(screen(d.c))[mid]
        assert "✖️ cancelled" in text and "closed by" not in text
        assert d.answers() == []  # the agent withdrew it: nothing is written for it
        assert d.t.requests == {}

    run(name, tmp_path, scenario)


@BACKENDS
@pytest.mark.parametrize("kind", ["permission", "question"])
def test_cancel_answers_a_request_the_agent_leaves_open(tmp_path, name, kind):
    """An agent that stays silent on the interrupt gets the cancelled answer in its own
    shape, and the message settles as cancelled."""

    async def scenario(d):
        d.closes_on_interrupt = False
        request_id, token = _ask(d, kind)
        await d.settle()
        mid = message_with(d, token)
        await d.t.cancel(None)
        await d.settle()
        assert d.interrupts() == 1
        assert d.answers() == [d.cancelled(request_id, question=kind == "question")]
        assert "✖️ cancelled" in dict(screen(d.c))[mid]

    run(name, tmp_path, scenario)


def _ask(d, kind):
    if kind == "permission":
        return d.ask_permission(), "touch cap-deny.txt"
    return d.ask_question("single"), "Favourite colour?"


# ── Result 8: the process ends ─────────────────────────────────────


async def _assert_settled_as_ended(d, request_id, mid):
    text = dict(screen(d.c))[mid]
    assert f"⏹ {d.agent} ended before an answer" in text
    assert d.answers() == []  # nothing is written to a process that is gone


@BACKENDS
def test_a_crashed_process_settles_the_request_and_never_gets_a_late_answer(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        mid = message_with(d, "touch cap-deny.txt")
        d.dies()
        await d.settle()
        await _assert_settled_as_ended(d, request_id, mid)
        assert d.t.requests == {}
        await d.respawn()  # the next process: the old request's answer never reaches it
        assert await d.t.backend_answer(request_id, ["allow"]) is False
        assert d.answers() == []

    run(name, tmp_path, scenario)


@BACKENDS
def test_closing_the_window_settles_the_request(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        mid = message_with(d, "touch cap-deny.txt")
        await d.t.on_close()
        await _assert_settled_as_ended(d, request_id, mid)

    run(name, tmp_path, scenario)


@BACKENDS
def test_a_bot_restart_settles_the_request(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        mid = message_with(d, "touch cap-deny.txt")
        await d.t.on_shutdown()
        await _assert_settled_as_ended(d, request_id, mid)

    run(name, tmp_path, scenario)


@BACKENDS
def test_ending_the_process_for_a_clear_settles_the_request(tmp_path, name):
    """`/clear` and a workspace switch end the process through `backend_end`."""

    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        mid = message_with(d, "touch cap-deny.txt")
        d.t.backend_end()
        await d.settle()
        await _assert_settled_as_ended(d, request_id, mid)

    run(name, tmp_path, scenario)


# ── A cancel while the card is still moving below the request ──────


@BACKENDS
@pytest.mark.parametrize("path", ["cancel", "process_exit", "turn_end", "close", "restart"])
def test_every_path_that_cancels_a_request_settles_it_while_the_card_move_waits(
    tmp_path, name, path
):
    """The request task is inside `_move_card_below`, waiting for the window's lock (a
    `submit` holds it across a spawn): whichever path ends the request, its message is
    rewritten and loses its buttons, never left as dead buttons."""
    note = {
        "cancel": "cancelled",
        "process_exit": "ended before an answer",
        "turn_end": "closed by",
        "close": "ended before an answer",
        "restart": "ended before an answer",
    }[path]

    async def scenario(d):
        await d.t.lock.acquire()  # the finalize boundary waits on it too: only pump, never drain
        try:
            d.ask_permission()
            await asyncio.sleep(0.1)
            mid = message_with(d, "touch cap-deny.txt")
            assert "Allow" in " ".join(d.c.buttons) and mid not in dict(d.c.bot.edits)
            if path == "cancel":
                await asyncio.wait_for(d.t.cancel(None), 2)
            elif path == "process_exit":
                d.dies()
            elif path == "turn_end":
                d.finish("done")
            elif path == "close":
                await d.t.on_close()
            else:
                await d.t.on_shutdown()
            await asyncio.sleep(0.1)
            assert note in dict(screen(d.c))[mid]
            assert mid in dict(d.c.bot.edits)
        finally:
            d.t.lock.release()

    run(name, tmp_path, scenario)


# ── /cancel while the window's lock is contended ───────────────────


@BACKENDS
def test_cancel_with_the_lock_contended_ends_the_turn_once(tmp_path, name):
    """A `submit` holds the lock across a spawn while `/cancel` runs: the interrupt's
    close reply (agy) or `result` (Claude) waits at the finalize boundary, and the cancel
    must neither hang nor end the same turn a second time."""

    async def scenario(d):
        finalized = []
        real = d.t._finalize_turn

        async def counting(*args, **kwargs):
            finalized.append(d.t.turn)
            return await real(*args, **kwargs)

        d.t._finalize_turn = counting
        seq = d.t.turn_seq
        turn = d.t.turn
        d.ask_permission()
        await d.settle()
        mid = message_with(d, "touch cap-deny.txt")
        await d.t.lock.acquire()
        try:
            await asyncio.wait_for(d.t.cancel(None), 2)  # returns: it waits on no lock
            await asyncio.sleep(0.1)
            assert "✖️ cancelled" in dict(screen(d.c))[mid]
        finally:
            d.t.lock.release()
        await d.settle()
        assert finalized == [turn]  # one turn, finalized once
        assert d.t.turn_seq == seq + 1
        assert not d.t.turn_open

    run(name, tmp_path, scenario)


# ── The agent closes a request itself ──────────────────────────────


@BACKENDS
def test_a_request_the_agent_closes_settles_as_closed_by_it(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        mid = message_with(d, "touch cap-deny.txt")
        d.agent_closes(request_id)
        await d.settle()
        assert f"closed by {d.agent}" in dict(screen(d.c))[mid]
        assert d.answers() == []

    run(name, tmp_path, scenario)


# ── Result 9: two requests at once ─────────────────────────────────


@BACKENDS
def test_two_requests_each_get_a_message_and_an_answer_by_their_id(tmp_path, name):
    async def scenario(d):
        first = d.ask_permission()
        second = d.ask_question("single")
        await d.settle()
        permission = message_with(d, "touch cap-deny.txt")
        question = message_with(d, "Favourite colour?")
        assert permission < question
        want = [accepted(d, second, "single", ["Red"]), d.denied(first)]
        await tap_pending(d, 1, 0)  # the question answered first: Red
        await tap_pending(d, 0, 1)  # then the permission: Deny
        assert d.answers() == want
        assert "⛔ denied" in dict(screen(d.c))[permission]
        assert "✔ Red" in dict(screen(d.c))[question]

    run(name, tmp_path, scenario)


# ── A question message that never renders ──────────────────────────


class _SendRefused(TelegramAPIError):
    def __init__(self):
        pass  # a bare API error: the send returns no message id


@BACKENDS
def test_a_question_that_never_renders_gets_the_agent_a_cancelled_answer_not_partial_picks(
    tmp_path, name
):
    """The second of two question messages is refused by the platform: the agent is not
    left waiting on a question nobody can see, and gets no partial picks."""

    async def scenario(d):
        real = d.c.bot.send_message

        async def refuse_the_animal(chat_id, text, **kw):
            if "Favourite animal?" in text:
                raise _SendRefused
            return await real(chat_id, text, **kw)

        d.c.bot.send_message = refuse_the_animal
        request_id = d.ask_question("two")
        await d.settle()
        colour = message_with(d, "Favourite colour?")
        assert not any("Favourite animal?" in text for text in shown(d))
        assert d.answers() == [d.cancelled(request_id, question=True)]
        assert "✖️ cancelled" in dict(screen(d.c))[colour]  # the shown one drops its buttons
        assert d.t.requests == {}

    run(name, tmp_path, scenario)


@BACKENDS
def test_a_request_the_agent_withdrew_is_never_answered(tmp_path, name):
    """The agent closed the request itself: the backend forgets it, so a later answer
    (a `/cancel`'s, a stray tap) writes nothing for it."""

    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        d.agent_closes(request_id)
        await d.settle()
        assert await d.t.backend_answer(request_id, None) is False
        assert await d.t.backend_answer(request_id, ["allow"]) is False
        assert d.answers() == []

    run(name, tmp_path, scenario)


# ── /stop ──────────────────────────────────────────────────────────


@BACKENDS
def test_stop_settles_the_waiting_request_and_writes_no_answer(tmp_path, name):
    async def scenario(d):
        request_id = d.ask_permission()
        await d.settle()
        mid = message_with(d, "touch cap-deny.txt")
        await d.c.send("/stop", window="555")
        await d.c.tap("Yes, close")
        await d.settle()
        assert f"⏹ {d.agent} ended before an answer" in dict(screen(d.c))[mid]
        assert d.answers() == []
        assert request_id not in d.t.requests
        if name == "agy":  # agy's /stop asks the session to close first
            assert d.process.requests("session/close")

    run(name, tmp_path, scenario)
