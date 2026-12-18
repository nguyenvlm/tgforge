"""A caller that leaves while its message call is a send step: a step still queued posts
nothing, a send already in flight lands settled (never as live buttons nothing answers),
and leaving raises no send-step notice, while the call's own error is still logged and
noticed. The callers are the request prompt of both backends, a plain send, a menu and a
text prompt."""

from __future__ import annotations

import asyncio
import logging

import pytest
from claude_fakes import screen
from request_fakes import DRIVERS, close

from tgforge.base.kernel import NOTICE_EXCEPTION
from tgforge.plugins.agent.window import REQUEST_CLOSED

BACKENDS = pytest.mark.parametrize("name", list(DRIVERS))


def run(name, tmp_path, scenario):
    async def main():
        d = DRIVERS[name](tmp_path)
        await d.begin()
        d.notices = []
        real = d.c.core.notice
        d.c.core.notice = lambda notice: (d.notices.append(notice), real(notice))[1]
        try:
            await scenario(d)
        finally:
            await close(d)

    asyncio.run(main())


def holding(d, token):
    """The platform's send of a message holding `token` waits on `release` (a flood wait, a
    slow call) after announcing itself on `entered`."""
    release, entered = asyncio.Event(), asyncio.Event()
    real = d.c.bot.send_message

    async def send_message(chat_id, text, **kw):
        if token in text:
            entered.set()
            await release.wait()
        return await real(chat_id, text, **kw)

    d.c.bot.send_message = send_message
    return release, entered


def posted(d, token):
    return [(mid, text) for mid, text in screen(d.c) if token in text]


# ── The caller leaves while its step is still queued ───────────────


@BACKENDS
def test_a_request_closed_while_its_send_is_queued_posts_nothing(tmp_path, name):
    async def scenario(d):
        release = asyncio.Event()

        async def slow_send_ahead():  # an earlier step in the window's order (a flood wait)
            await release.wait()

        d.t._send_in_order(slow_send_ahead)
        request_id = d.ask_permission()
        await asyncio.sleep(0.2)  # the request's prompt send queues behind it
        d.agent_closes(request_id)
        await asyncio.sleep(0.2)
        release.set()
        await d.settle()
        assert posted(d, "touch cap-deny.txt") == []  # the step never posted
        assert d.c.core.pending_callbacks == {} and d.c.buttons == []
        assert d.notices == []  # no `send step … InvalidStateError`

    run(name, tmp_path, scenario)


@BACKENDS
def test_a_plain_send_and_a_menu_cancelled_while_queued_post_nothing(tmp_path, name):
    async def scenario(d):
        release = asyncio.Event()

        async def slow_send_ahead():
            await release.wait()

        d.t._send_in_order(slow_send_ahead)
        sending = asyncio.create_task(d.t.send("PLAIN TEXT"))
        asking = asyncio.create_task(d.t.menu("MENU TITLE", [("A", "a")]))
        await asyncio.sleep(0.2)
        sending.cancel()
        asking.cancel()
        await asyncio.gather(sending, asking, return_exceptions=True)
        release.set()
        await d.settle()
        assert posted(d, "PLAIN TEXT") == [] and posted(d, "MENU TITLE") == []
        assert d.c.core.pending_callbacks == {}
        assert d.notices == []

    run(name, tmp_path, scenario)


# ── The caller leaves while its send is in flight ──────────────────


@BACKENDS
def test_a_request_closed_while_its_send_is_in_flight_lands_settled(tmp_path, name):
    async def scenario(d):
        release, entered = holding(d, "touch cap-deny.txt")
        request_id = d.ask_permission()
        await asyncio.wait_for(entered.wait(), 2)  # the send is on the wire
        d.agent_closes(request_id)
        await asyncio.sleep(0.2)
        release.set()
        await d.settle()
        [(mid, text)] = posted(d, "touch cap-deny.txt")
        assert f"closed by {d.agent}" in text  # rewritten: the buttons are gone
        assert (mid, text) in d.c.bot.edits
        assert d.c.core.pending_callbacks == {}
        assert d.notices == []

    run(name, tmp_path, scenario)


@BACKENDS
def test_a_menu_cancelled_while_its_send_is_in_flight_loses_its_buttons(tmp_path, name):
    async def scenario(d):
        release, entered = holding(d, "MENU TITLE")
        asking = asyncio.create_task(d.t.menu("MENU TITLE", [("A", "a")]))
        await asyncio.wait_for(entered.wait(), 2)
        asking.cancel()
        await asyncio.sleep(0.1)
        release.set()
        await asyncio.gather(asking, return_exceptions=True)
        await d.settle()
        [(mid, _text)] = posted(d, "MENU TITLE")
        assert mid in d.c.bot.markup_cleared
        assert d.notices == []

    run(name, tmp_path, scenario)


@BACKENDS
def test_a_request_closed_after_its_send_landed_but_before_it_resumed_lands_settled(tmp_path, name):
    """The send returns and the request closes in the same loop pass, before the asker
    reads the message id: the cancel handler settles the landed message."""

    async def scenario(d):
        real = d.c.bot.send_message
        request_id = None

        async def send_message(chat_id, text, **kw):
            result = await real(chat_id, text, **kw)
            if "touch cap-deny.txt" in text:  # landed: the close comes before the asker wakes
                d.t._close_requests(REQUEST_CLOSED.format(agent=d.t.agent_name), request_id)
            return result

        d.c.bot.send_message = send_message
        request_id = d.ask_permission()
        await d.settle()
        [(mid, text)] = posted(d, "touch cap-deny.txt")
        assert f"closed by {d.agent}" in text  # rewritten: the buttons are gone
        assert [edit for edit in d.c.bot.edits if edit[0] == mid] == [(mid, text)]
        assert d.c.core.pending_callbacks == {}
        assert d.notices == []

    run(name, tmp_path, scenario)


@BACKENDS
def test_a_text_prompt_cancelled_while_its_send_is_in_flight_loses_its_button(tmp_path, name):
    async def scenario(d):
        release, entered = holding(d, "TEXT PROMPT")
        asking = asyncio.create_task(d.t.ask_text("TEXT PROMPT"))
        await asyncio.wait_for(entered.wait(), 2)
        asking.cancel()
        await asyncio.sleep(0.1)
        release.set()
        await asyncio.gather(asking, return_exceptions=True)
        await d.settle()
        [(mid, _text)] = posted(d, "TEXT PROMPT")
        assert mid in d.c.bot.markup_cleared
        assert d.notices == []

    run(name, tmp_path, scenario)


# ── A failing call whose caller left is still reported ─────────────


@BACKENDS
def test_a_failing_call_whose_caller_left_is_still_logged_and_noticed(tmp_path, name, caplog):
    async def scenario(d):
        release, entered = asyncio.Event(), asyncio.Event()

        async def failing_call():
            entered.set()
            await release.wait()
            raise KeyError("lost-on-the-wire")

        calling = asyncio.create_task(d.t.run_message_call(failing_call))
        await asyncio.wait_for(entered.wait(), 2)
        calling.cancel()  # the caller leaves mid-call
        await asyncio.gather(calling, return_exceptions=True)
        release.set()
        await d.settle()
        exceptions = [n for n in d.notices if n.kind == NOTICE_EXCEPTION]
        assert [n.what for n in exceptions] == ["send step"]
        assert "lost-on-the-wire" in str(exceptions[0].error)

    with caplog.at_level(logging.ERROR):
        run(name, tmp_path, scenario)
    assert any("send step failed" in r.getMessage() for r in caplog.records)
