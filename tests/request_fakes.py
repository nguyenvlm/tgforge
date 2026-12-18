"""One driver per backend for the request tests: it opens a running turn over a scripted
process, feeds the captured permission and question requests (`fixtures/agy_acp_requests.jsonl`,
`fixtures/claude_control_requests.jsonl`) and reads back what the window wrote to the agent, so
a test about the window's request handling runs unchanged against both backends."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import agy_fakes
import claude_fakes
from claude_fakes import THREAD, FakeStdin, drain, screen, texts

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CLAUDE = {
    row["name"]: row["event"]
    for row in map(
        json.loads, (FIXTURES / "claude_control_requests.jsonl").read_text().splitlines()
    )
}
QUESTIONS = ("single", "two", "multi")


def user_message(c, text):
    """The user's own message in the thread (inbound, so the bot never sent it)."""
    mid = c.bot._id()
    c.bot.created.append((mid, int(THREAD), text))
    return mid


class _LiveStdout:
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.consumed = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        line = await self.queue.get()
        if line is None:
            raise StopAsyncIteration
        self.consumed += 1
        return line


class _HookedStdin(FakeStdin):
    """A stdin that tells its process what was written, as the CLI reacts to it."""

    def __init__(self, process):
        super().__init__()
        self._process = process

    def write(self, b):
        super().write(b)
        self._process.on_write(json.loads(b))


class LiveProc:
    """A Claude CLI that prints what the test feeds it, and records what it is written.
    `on_interrupt` is called when an `interrupt` control request is written (the CLI's
    reaction: it withdraws the waiting requests, `capture/cl_cancel_manual` t=5.87-5.88)."""

    def __init__(self):
        self.returncode = None
        self.pid = 0
        self.stdin = _HookedStdin(self)
        self.stdout = _LiveStdout()
        self.on_interrupt = None

    def on_write(self, message: dict) -> None:
        request = message.get("request") or {}
        if message.get("type") == "control_request" and request.get("subtype") == "interrupt":
            if self.on_interrupt is not None:
                self.on_interrupt(message["request_id"])

    def feed(self, event: dict) -> None:
        self.stdout.queue.put_nowait(claude_fakes.line(event))

    def kill(self):
        if self.returncode is None:
            self.returncode = -9
            self.stdout.queue.put_nowait(None)

    async def wait(self):
        return self.returncode

    def written(self) -> list[dict]:
        return [json.loads(raw) for raw in self.stdin.writes]


class Driver:
    """What a request test does to a backend. `begin()` opens a running turn; `ask_*`
    feed a request and return its id; `answers()` lists what the window wrote back as
    `(request id, the backend's answer body)`."""

    name = ""
    agent = ""  # the agent's name in the window's text
    # the agent closes its waiting requests when the interrupt arrives, as captured; a
    # test sets False for an agent that stays silent
    closes_on_interrupt = True

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.count = 0  # requests fed so far (each gets its own id)

    def next_id(self) -> str:
        self.count += 1
        return str(self.count)


class AgyDriver(Driver):
    name = "agy"
    agent = "agy"

    async def begin(self):
        self.c = agy_fakes.client(self.tmp_path)
        self.t = agy_fakes.window(self.c, self.tmp_path)
        await self.t.submit("go", reply_to=user_message(self.c, "go"))
        self.process = self.t.agents[0]
        self.hook_interrupt()
        await self.settle()

    def hook_interrupt(self) -> None:
        """`session/cancel` makes agy reply the prompt `cancelled` and close its requests
        (`notes.md` difference 5)."""
        answer = self.process.answer

        def answer_and_close(msg):
            answer(msg)
            if msg.get("method") == "session/cancel" and self.closes_on_interrupt:
                self.agent_closes(None)

        self.process.answer = answer_and_close

    async def settle(self):
        await agy_fakes.settle(self.c, self.t)

    def ask_permission(self, tool: str = "permission_request") -> str:
        msg = agy_fakes.message(tool)
        msg["id"] = request_id = self.next_id()
        self.process.send(msg)
        return request_id

    def ask_question(self, kind: str = "single") -> str:
        msg = agy_fakes.message(f"elicitation_{kind}")
        msg["id"] = request_id = self.next_id()
        self.process.send(msg)
        return request_id

    def answers(self) -> list[tuple[str, dict]]:
        return [
            (m["id"], m.get("result", m.get("error")))
            for m in self.process.received
            if "id" in m and "method" not in m
        ]

    def allowed(self, request_id: str) -> tuple[str, dict]:
        return request_id, {"outcome": {"outcome": "selected", "optionId": "allow"}}

    def denied(self, request_id: str) -> tuple[str, dict]:
        return request_id, {"outcome": {"outcome": "selected", "optionId": "deny"}}

    def cancelled(self, request_id: str, question: bool = False) -> tuple[str, dict]:
        return request_id, (
            {"action": "cancel"} if question else {"outcome": {"outcome": "cancelled"}}
        )

    def interrupts(self) -> int:
        return len(self.process.requests("session/cancel"))

    def agent_closes(self, request_id: str) -> None:
        """agy ends the prompt, and with it the request (a cancel is how it did)."""
        msg = copy.deepcopy(agy_fakes.ACP["prompt_reply_cancelled_with_request"])
        msg["id"] = self.process.prompt_ids()[0]
        self.process.send(msg)

    def says(self, text: str) -> None:
        self.process.send(agy_fakes.text_chunk("agent_message_chunk", text))

    def finish(self, answer: str) -> None:
        """The turn ends with `answer`."""
        self.says(answer)
        msg = copy.deepcopy(agy_fakes.ACP["prompt_reply_end_turn"])
        msg["id"] = self.process.prompt_ids()[0]
        self.process.send(msg)

    def dies(self) -> None:
        self.process.kill()

    async def respawn(self):
        """The next prompt starts a fresh process (the old one gone)."""
        await self.settle()
        await self.t.submit("again", reply_to=user_message(self.c, "again"))
        self.process = self.t.agents[-1]
        self.hook_interrupt()
        await self.settle()


class ClaudeDriver(Driver):
    name = "claude"
    agent = "Claude"

    async def begin(self):
        self.c = claude_fakes.client(self.tmp_path)
        self.t = claude_fakes.window(self.c, self.tmp_path)
        self.t._open_holder()
        self.t.pending_writes = [{"is_initiator": True, "bubble_id": None, "reply_to": None}]
        await drain(self.c, self.t)
        self.attach(LiveProc())

    def attach(self, process: LiveProc) -> None:
        self.process = process
        process.on_interrupt = self.cli_withdraws
        self.t.proc = process
        self.t.reader_task = asyncio.create_task(self.t._reader())

    def cli_withdraws(self, interrupt_id: str) -> None:
        """The CLI's reaction to an `interrupt`: it withdraws each waiting request, then
        answers the interrupt and ends the turn with a `result` (`capture/cl_cancel_manual`
        t=5.87-5.89)."""
        if not self.closes_on_interrupt:
            return
        for request_id in list(self.t.requests):
            self.process.feed({"type": "control_cancel_request", "request_id": request_id})
        self.process.feed(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": interrupt_id,
                    "response": {"still_queued": []},
                },
            }
        )
        self.process.feed(json.loads(claude_fakes.result("")))  # and ends the turn

    async def settle(self):
        await asyncio.sleep(0.05)
        await drain(self.c, self.t)

    def _request(self, name: str, request_id: str) -> dict:
        event = copy.deepcopy(CLAUDE[name])
        event["request_id"] = request_id
        return event

    def ask_permission(self, tool: str = "can_use_tool_bash") -> str:
        request_id = self.next_id()
        self.process.feed(self._request(tool, request_id))
        return request_id

    def ask_question(self, kind: str = "single") -> str:
        request_id = self.next_id()
        self.process.feed(self._request(f"can_use_tool_ask_{kind}", request_id))
        return request_id

    def answers(self) -> list[tuple[str, dict]]:
        return [
            (m["response"]["request_id"], m["response"].get("response", m["response"]))
            for m in self.process.written()
            if m.get("type") == "control_response"
        ]

    def _input(self, request_id: str) -> dict:
        return self.t.asks[request_id][1]["input"]

    def allowed(self, request_id: str) -> tuple[str, dict]:
        return request_id, {"behavior": "allow", "updatedInput": self._input(request_id)}

    def denied(self, request_id: str) -> tuple[str, dict]:
        return request_id, {"behavior": "deny", "message": "The user denied this tool call."}

    def cancelled(self, request_id: str, question: bool = False) -> tuple[str, dict]:
        return request_id, {"behavior": "deny", "message": "cancelled", "interrupt": True}

    def interrupts(self) -> int:
        return sum(
            1
            for m in self.process.written()
            if m.get("type") == "control_request" and m["request"]["subtype"] == "interrupt"
        )

    def agent_closes(self, request_id: str) -> None:
        self.process.feed({"type": "control_cancel_request", "request_id": request_id})

    def says(self, text: str) -> None:
        self.process.feed(json.loads(claude_fakes.assistant_text(text)))

    def finish(self, answer: str) -> None:
        """The turn ends with `answer`."""
        self.process.feed(json.loads(claude_fakes.result(answer)))

    def dies(self) -> None:
        self.process.kill()

    async def respawn(self):
        await self.settle()
        self.t._open_holder()
        self.t.pending_writes = [{"is_initiator": True, "bubble_id": None, "reply_to": None}]
        self.attach(LiveProc())
        await self.settle()


DRIVERS = {"agy": AgyDriver, "claude": ClaudeDriver}


async def tap_pending(driver: Driver, position: int, index: int) -> None:
    """Tap button `index` of the `position`th prompt still waiting for a tap (oldest
    first), whichever keyboard is newest on screen."""
    c = driver.c
    pid = list(c.core.pending_callbacks)[position]
    cb = SimpleNamespace(
        id="tap", data=f"{pid}:{index}", message=None, from_user=SimpleNamespace(id=c._user)
    )
    await c.core.handle_tap(c.adapter.to_tap(cb))
    await driver.settle()


async def close(driver: Driver) -> None:
    """End a test: close the window (stops the reader, reaps the process)."""
    await driver.t.on_close()


def shown(driver: Driver) -> list[str]:
    """The thread's messages, oldest first."""
    return texts(driver.c)


def message_with(driver: Driver, token: str) -> int:
    """The id of the one message in the thread whose text holds `token`."""
    found = [mid for mid, text in screen(driver.c) if token in text]
    assert len(found) == 1, (token, [t for _m, t in screen(driver.c)])
    return found[0]
