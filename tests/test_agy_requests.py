"""What is agy's own in a request: the `initialize` capability, the Deny's mark on the tool
call, the denied turn's answer, and a message sent while a request waits (agy refuses the
prompt then: `fixtures/agy_acp_requests.jsonl`, captured from agy 1.5.18)."""

from __future__ import annotations

import asyncio

from agy_fakes import ACP, client, message, settle, window
from claude_fakes import texts
from request_fakes import user_message

from tgforge.plugins.agy import backend
from tgforge.plugins.agy.backend import DENIED


def _reply(agent, prompt_index, name):
    agent.send({**ACP[name], "id": agent.prompt_ids()[prompt_index]})


async def _started(tmp_path, text="touch it"):
    c = client(tmp_path)
    t = window(c, tmp_path)
    await t.submit(text, reply_to=user_message(c, text))
    return c, t, t.agents[0]


def test_initialize_advertises_question_forms(tmp_path):
    async def scenario():
        _c, t, agent = await _started(tmp_path)
        initialize = agent.requests("initialize")[0]["params"]
        assert initialize["clientCapabilities"] == {"elicitation": {"form": {}}}
        await t.on_close()

    asyncio.run(scenario())


def test_a_denied_call_ends_the_turn_naming_the_command(tmp_path):
    """Deny → the call's failed update reads as denied in the timeline, and a turn agy
    ends with no text says which command was denied (it was `(no reply)`)."""

    async def scenario():
        c, t, agent = await _started(tmp_path)
        agent.send(message("tool_call_started"))
        agent.send(message("permission_request"))
        await settle(c, t)
        await c.tap("Deny")
        await settle(c, t)
        agent.send(message("tool_call_failed_user_denied"))
        _reply(agent, 0, "prompt_reply_after_denial")
        await settle(c, t)
        command = "touch cap-deny.txt && ls -l cap-deny.txt"
        assert f"⚠️ agy stopped: {command} was denied" in texts(c)
        assert "(no reply)" not in texts(c)
        assert DENIED in " ".join(c.bot.rich.values()) + " ".join(texts(c))
        await t.on_close()

    asyncio.run(scenario())


def test_an_allowed_call_is_not_marked_denied(tmp_path):
    async def scenario():
        c, t, agent = await _started(tmp_path)
        agent.send(message("permission_request"))
        await settle(c, t)
        await c.tap("Allow")
        await settle(c, t)
        assert t.stream.denied == set()
        await t.on_close()

    asyncio.run(scenario())


def test_a_message_sent_while_a_request_waits_reaches_agy_after_the_answer(tmp_path):
    """agy answers a prompt sent while a request waits with an error: the window keeps
    the message queued (its `queued ✓` shows) and sends it once the request is answered."""

    async def scenario():
        c, t, agent = await _started(tmp_path)
        agent.send(message("permission_request"))
        await settle(c, t)
        await t.submit("also this", reply_to=user_message(c, "also this"))
        await settle(c, t)
        assert "queued ✓" in texts(c)
        assert len(agent.prompt_ids()) == 1  # held: agy would refuse it now
        assert t.turn_open  # and the turn runs on
        await c.tap("Allow")
        await settle(c, t)
        assert len(agent.prompt_ids()) == 2
        sent = agent.requests("session/prompt")[1]
        assert sent["params"]["prompt"][0]["text"] == "also this"
        assert [str(i) for i in agent.prompt_ids()] == t.prompts  # the id the window tracks
        await t.on_close()

    asyncio.run(scenario())


def test_agys_busy_error_to_a_prompt_does_not_end_the_turn(tmp_path):
    """The request reached agy before the prompt did: agy's captured error reply to the
    prompt is no turn end; the prompt is sent again after the answer."""

    async def scenario():
        c, t, agent = await _started(tmp_path)
        await t.submit("also this", reply_to=user_message(c, "also this"))
        agent.send(message("permission_request"))
        await settle(c, t)
        busy = {**ACP["prompt_busy_error"], "id": agent.prompt_ids()[1]}
        agent.send(busy)
        await settle(c, t)
        assert t.turn_open and t.busy
        assert len(agent.prompt_ids()) == 2  # not resent while the request waits
        await c.tap("Allow")
        await settle(c, t)
        assert agent.prompt_ids()[2] == agent.prompt_ids()[1]  # the same prompt, again
        assert t.turn_open
        await t.on_close()

    asyncio.run(scenario())


def test_a_multi_select_form_has_no_translation():
    params = ACP["elicitation_multi"]["params"]
    assert backend.elicitation_event("1", params) is None
    single = backend.elicitation_event("1", ACP["elicitation_single"]["params"])
    event, ask = single
    assert [q.text for q in event.questions] == ["Favourite colour?"]
    assert [(o.label, o.value) for o in event.questions[0].options] == [("Red", "1"), ("Blue", "2")]
    assert ask.keys == ["q1"]  # the `q1_other` free-text field is not a question


def test_a_request_agy_closes_while_the_turn_runs_on_is_forgotten(tmp_path):
    """agy closes the request with the earlier prompt's `cancelled` reply while a held
    prompt keeps the turn (and the process) running: the request is dropped, never
    answered later, and its message reads `closed by agy`."""

    async def scenario():
        c, t, agent = await _started(tmp_path)
        agent.send(message("permission_request"))
        await settle(c, t)
        await t.submit("also this", reply_to=user_message(c, "also this"))
        agent.send({**ACP["prompt_reply_cancelled_with_request"], "id": agent.prompt_ids()[0]})
        await settle(c, t)
        assert t.turn_open and t.backend_alive()  # the turn runs on under the held prompt
        assert len(agent.prompt_ids()) == 2  # the held prompt went out with the close
        assert await t.backend_answer("1", None) is False
        assert [m for m in agent.received if "id" in m and "method" not in m] == []
        assert any("closed by agy" in text for text in texts(c))
        await t.on_close()

    asyncio.run(scenario())
