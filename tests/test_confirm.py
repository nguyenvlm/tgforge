"""ask_buttons appends a Cancel by default (tap or timeout → None), overridable
with cancel=False (omit) or a string (relabel); a real pick still returns its value."""

from __future__ import annotations

import asyncio

from tgforge.testing import TestClient


def test_cancel_appended_by_default_returns_none(tmp_path):
    async def scenario():
        c = TestClient(home=str(tmp_path))
        task = asyncio.create_task(c.core.ask_buttons("0", "Pick?", [("A", "a"), ("B", "b")]))
        await c.pump()
        assert "Cancel" in c.buttons  # auto-appended
        await c.tap("Cancel")
        value, _ = await asyncio.wait_for(task, 2)
        assert value is None

    asyncio.run(scenario())


def test_real_pick_still_returns_its_value(tmp_path):
    async def scenario():
        c = TestClient(home=str(tmp_path))
        task = asyncio.create_task(c.core.ask_buttons("0", "Pick?", [("A", "a"), ("B", "b")]))
        await c.pump()
        await c.tap("B")
        value, _ = await asyncio.wait_for(task, 2)
        assert value == "b"

    asyncio.run(scenario())


def test_cancel_false_omits_the_option(tmp_path):
    async def scenario():
        c = TestClient(home=str(tmp_path))
        task = asyncio.create_task(c.core.ask_buttons("0", "Pick?", [("A", "a")], cancel=False))
        await c.pump()
        assert "Cancel" not in c.buttons
        await c.tap("A")
        value, _ = await asyncio.wait_for(task, 2)
        assert value == "a"

    asyncio.run(scenario())


def test_cancel_string_relabels(tmp_path):
    async def scenario():
        c = TestClient(home=str(tmp_path))
        task = asyncio.create_task(c.core.ask_buttons("0", "Pick?", [("A", "a")], cancel="Dismiss"))
        await c.pump()
        assert "Dismiss" in c.buttons and "Cancel" not in c.buttons
        await c.tap("Dismiss")
        value, _ = await asyncio.wait_for(task, 2)
        assert value is None

    asyncio.run(scenario())


def test_cancel_tap_announces_its_label_not_timeout(tmp_path):
    async def scenario():
        c = TestClient(home=str(tmp_path))
        task = asyncio.create_task(
            c.core.ask_buttons("0", "Pick?", [("A", "a")], announce=lambda label: f"➜ {label}")
        )
        await c.pump()
        await c.tap("Cancel")
        await asyncio.wait_for(task, 2)
        assert "➜ Cancel" in c.edits  # a cancel tap is not a timeout note

    asyncio.run(scenario())


def test_a_cancelled_asker_removes_the_buttons(tmp_path):
    """The task awaiting a prompt is cancelled (a `/cancel`, a closing window): its
    buttons go, instead of staying on screen as dead taps."""

    async def scenario():
        c = TestClient(home=str(tmp_path))
        task = asyncio.create_task(c.core.ask_buttons("0", "Pick?", [("A", "a")]))
        await c.pump()
        message_id = c.bot.created[-1][0]
        assert message_id not in c.bot.markup_cleared
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert c.bot.markup_cleared == [message_id]

    asyncio.run(scenario())


def test_a_cancelled_asker_rewrites_the_prompt_with_announce_none(tmp_path):
    async def scenario():
        c = TestClient(home=str(tmp_path))
        labels = []

        def announce(label):
            labels.append(label)
            return "⏹ gone" if label is None else f"➜ {label}"

        task = asyncio.create_task(
            c.core.ask_buttons("0", "Pick?", [("A", "a")], announce=announce)
        )
        await c.pump()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert labels == [None]
        assert c.edits == ["⏹ gone"]

    asyncio.run(scenario())


def test_no_timeout_waits_past_the_default_limit(tmp_path, monkeypatch):
    """`timeout=None` waits for a tap however long it takes: the clock jumps past the
    default 300 s and the prompt still answers."""
    import time

    async def scenario():
        c = TestClient(home=str(tmp_path))
        timed = asyncio.create_task(c.core.ask_buttons("0", "Timed?", [("B", "b")]))
        await c.pump()
        waiting = asyncio.create_task(
            c.core.ask_buttons("0", "Pick?", [("A", "a")], timeout=None, cancel=False)
        )
        await c.pump()
        real = time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real() + 400)
        await asyncio.sleep(0.05)
        assert timed.done() and timed.result()[0] is None  # the default limit passed
        assert not waiting.done()
        monkeypatch.setattr(time, "monotonic", real)
        await c.tap("A")
        value, _ = await asyncio.wait_for(waiting, 2)
        assert value == "a"

    asyncio.run(scenario())


def test_on_shown_runs_once_the_prompt_is_on_screen(tmp_path):
    async def scenario():
        c = TestClient(home=str(tmp_path))
        seen = []

        async def on_shown(message_id):
            seen.append((message_id, message_id in [m[0] for m in c.bot.created]))

        task = asyncio.create_task(
            c.core.ask_buttons("0", "Pick?", [("A", "a")], on_shown=on_shown)
        )
        await c.pump()
        assert seen == [(c.bot.created[-1][0], True)]
        await c.tap("A")
        await asyncio.wait_for(task, 2)

    asyncio.run(scenario())


def test_a_cancel_while_on_shown_waits_still_removes_the_buttons(tmp_path):
    """The prompt is on screen but the asker is still inside `on_shown` (waiting on a
    lock): cancelling it there must drop the buttons like a cancel during the tap wait."""

    async def scenario():
        c = TestClient(home=str(tmp_path))
        entered, never = asyncio.Event(), asyncio.Event()

        async def on_shown(_message_id):
            entered.set()
            await never.wait()

        task = asyncio.create_task(
            c.core.ask_buttons(
                "0", "Pick?", [("A", "a")], on_shown=on_shown, announce=lambda _label: "⏹ gone"
            )
        )
        await asyncio.wait_for(entered.wait(), 2)
        message_id = c.bot.created[-1][0]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert (message_id, "⏹ gone") in c.bot.edits
        assert c.core.pending_callbacks == {}

    asyncio.run(scenario())
