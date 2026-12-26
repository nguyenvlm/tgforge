"""The agy backend's translation: ACP `session/update` payloads and transcript steps →
the agent core's neutral events. Pure functions over an explicit `StreamState`, so the
rules are testable against the captured payloads without a process.

Turn boundaries (the window applies them, `driver.py`). agy 1.5.x replies to a prompt
while its background command runs; agy 1.6 holds the reply until everything it left
running has ended (a background command, a timer or recurring schedule of its `schedule`
tool, a subagent), so both orders are handled:
- a prompted turn ends on the `session/prompt` reply of its newest prompt, or, while
  agy holds that reply, on the transcript's answer step (a `PLANNER_RESPONSE` with
  content and no `tool_calls`, after the newest prompt's `USER_INPUT` step) with a
  background `run_command` still running (ACP has not ended it and the transcript showed
  its background task, which names the command): the turn settles, the held reply later
  changes nothing; an answer step read before that mark settles the turn when it lands;
  with anything else running (ACP does not show a running subagent), the answer step
  settles the turn once it stood `ANSWER_SETTLE` seconds with no reply (`driver.py`);
- an earlier prompt's reply while a newer one is outstanding is the fold signal: the
  next prompt joined the running turn;
- a `run_command` tool call still running when its turn ends is a background job; its
  `tool_call_update` `completed` / `failed` ends it and starts a wake turn;
- a wake turn (no prompt outstanding) ends on the next transcript step that is a
  `PLANNER_RESPONSE` with no `tool_calls`, or an error step (`ERROR_MESSAGE`, or a step
  whose status is `ERROR`); the `SYSTEM_MESSAGE` that a timer, a recurring schedule, a
  subagent or a command (ended, or still running after 300 s) sends agy opens one when
  no turn runs (`wakes_agy`);
- each streamed chunk carries `messageId: step-N`, N the transcript step: a new N closes
  the block, and a chunk of a step the transcript already settled or ended is dropped.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from tgforge.plugins.agent.render import tool_line
from tgforge.plugins.agent.session import (
    BlockDone,
    JobEnded,
    JobStarted,
    MessageDone,
    Option,
    PermissionRequest,
    Question,
    QuestionRequest,
    StepStart,
    TextDelta,
    ThoughtDelta,
    Title,
    ToolEnd,
    ToolStart,
    Usage,
)

JOB_TOOL = "run_command"  # the tool whose call can outlive its turn as a job
SCHEDULE_TOOL = "schedule"  # its call runs until its timer fired, a recurring one for good
_ENDED = ("completed", "failed")
_STEP_ID_RE = re.compile(r"step-(\d+)")
_TASK_COMMAND_RE = re.compile(r"Task Description: (.*?)\nTask logs are available", re.DOTALL)
_SCHEDULE_TASK_RE = re.compile(r"Task Description: (?:Timer|Cron): ")
_SKILL_PATH_RE = re.compile(r"(?:^|/)skills/([^/]+)/SKILL\.md$")
READ_TOOLS = ("read_file", "view_file")  # agy has no skill tool: it opens the skill file
# The keys naming the file a call works on: its tool line shows that path.
FILE_KEYS = ("AbsolutePath", "Path", "TargetFile", "DirectoryPath")
# A call with no file and no `toolSummary` shows these short fields of its input.
SHORT_FIELDS = {
    "call_mcp_tool": ("ServerName", "ToolName"),
    "find_by_name": ("Pattern",),
    "generate_image": ("ImageName",),
    "grep_search": ("Query",),
    "invoke_subagent": ("TypeName", "Role"),
    "manage_task": ("Action", "TaskId"),
    "read_url_content": ("Url",),
    "schedule": ("CronExpression", "DurationSeconds"),
    "search_web": ("query",),
    "send_message": ("Recipient",),
}
BACKGROUND_TASK = "Tool is running as a background task"
_TASK_MESSAGE_RE = re.compile(r"\[Message\] timestamp=\S+ sender=\S+ priority=\S+ content=")
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)
DENIED = "denied: you denied this tool call"


@dataclass
class StreamState:
    """What the translation keeps between updates: the block being streamed
    (`text` / `thinking`) and its step, the newest settled step, every tool call seen
    (id → name, label, command, status, whether the transcript showed it running in the
    background, whether it is a job), and the ids of the tool calls the user denied."""

    live: str | None = None
    step: int | None = None  # the transcript step the live block streams (its `messageId`)
    settled_step: int = -1  # the newest step a turn settled or ended on: its chunks are late
    # the commands of background-task steps read before their tool call arrived (None: the
    # step named none): the call to start with that command is the background one
    pending_background: list[str | None] = field(default_factory=list)
    marked: bool = False  # a command got its background mark: the window re-checks its answer
    tools: dict[str, dict] = field(default_factory=dict)
    denied: set[str] = field(default_factory=set)


@dataclass
class OpenAsk:
    """An agent request the window forwarded: the client of the process that sent it and
    its JSON-RPC id (the answer goes there only), the denied tool call, which option
    values grant, and a question form's property keys in order."""

    client: object
    rpc_id: object
    tool_id: str | None = None
    allows: dict[str, bool] = field(default_factory=dict)
    keys: list[str] = field(default_factory=list)


_QUESTION_KEY_RE = re.compile(r"q\d+")


def permission_event(request_id: str, params: dict) -> tuple[PermissionRequest, OpenAsk]:
    """A `session/request_permission` → the neutral request, and what answers it."""
    call = params.get("toolCall") or {}
    options = [
        Option(
            o.get("name") or o["optionId"],
            o["optionId"],
            str(o.get("kind", "")).startswith("allow"),
        )
        for o in params.get("options") or []
    ]
    event = PermissionRequest(
        request_id, tool_line(call.get("name") or "tool", call.get("rawInput")), options
    )
    ask = OpenAsk(None, None, call.get("toolCallId"), {o.value: o.allows for o in options})
    return event, ask


def elicitation_event(request_id: str, params: dict) -> tuple[QuestionRequest, OpenAsk] | None:
    """An `elicitation/create` form → the neutral questions (one per `q<N>` property
    with `oneOf` choices), and what answers it; None when the form holds a multi-select
    question (`type: array`), any other kind of field, or no question."""
    if params.get("mode") != "form":
        return None
    properties = (params.get("requestedSchema") or {}).get("properties") or {}
    keys = [k for k in properties if _QUESTION_KEY_RE.fullmatch(k)]
    questions = []
    for key in keys:
        choices = properties[key].get("oneOf")
        if properties[key].get("type") != "string" or not choices:
            return None
        title = properties[key].get("title") or key
        questions.append(
            Question(title, [Option(c.get("title") or c["const"], c["const"]) for c in choices])
        )
    if not questions:
        return None
    return QuestionRequest(request_id, questions), OpenAsk(None, None, keys=keys)


def _content_text(update: dict) -> str:
    content = update.get("content")
    return content.get("text", "") if isinstance(content, dict) else ""


def _chunk_step(update: dict) -> int | None:
    """The transcript step a chunk belongs to (`messageId` `step-N`), None without one
    (agy 1.5.x)."""
    match = _STEP_ID_RE.fullmatch(str(update.get("messageId") or ""))
    return int(match.group(1)) if match else None


def close_block(state: StreamState) -> list:
    """End the block being streamed, if any."""
    if state.live is None:
        return []
    kind, state.live, state.step = state.live, None, None
    return [BlockDone(kind), MessageDone()]


def _stream(state: StreamState, kind: str, event, step: int | None) -> list:
    """A chunk joins the live block of its kind and step; another kind or another step
    closes it first. A chunk of a step already settled is dropped."""
    if step is not None and step <= state.settled_step:
        return []
    new_step = step is not None and state.step is not None and step != state.step
    out = close_block(state) if state.live is not None and (state.live != kind or new_step) else []
    state.live = kind
    state.step = step if step is not None else state.step
    out.append(event)
    return out


def _tool_output(update: dict) -> str:
    raw = update.get("rawOutput")
    if isinstance(raw, dict) and isinstance(raw.get("output"), str):
        return raw["output"].strip()
    parts = [
        c["content"].get("text", "")
        for c in update.get("content") or []
        if isinstance(c, dict) and isinstance(c.get("content"), dict)
    ]
    return "\n".join(p for p in parts if p).strip()


def _tool_input(update: dict):
    raw = update.get("rawInput")
    return raw if isinstance(raw, dict) else None


def command_line_shown(tool_input: dict) -> str | None:
    """What a `run_command` line shows of its call: its `toolSummary`, else the command's
    first non-empty line, then ` …` when later lines were dropped; None without either."""
    summary = _field_text(tool_input, "toolSummary")
    if summary:
        return summary
    command = tool_input.get("CommandLine")
    lines = [line.strip() for line in command.splitlines() if line.strip()] if command else []
    if not lines:
        return None
    return f"{lines[0]} …" if len(lines) > 1 else lines[0]


def _field_text(tool_input: dict, key: str) -> str | None:
    """A call field as shown text: a string stripped, or a number as text (a bool is an
    int, so it shows too); None when empty or of another type."""
    value = tool_input.get(key)
    if isinstance(value, str):
        return value.strip() or None
    return str(value) if isinstance(value, (int, float)) else None


def _short_detail(name: str, tool_input: dict) -> str | None:
    """What any other call's line shows: the file path it works on, else its
    `toolSummary`, else its tool's `SHORT_FIELDS` joined by ` · `; None without any
    (never a content field: a file's text, a prompt or a message body)."""
    for key in (*FILE_KEYS, "toolSummary"):
        text = _field_text(tool_input, key)
        if text:
            return text
    shown = [_field_text(tool_input, key) for key in SHORT_FIELDS.get(name, ())]
    return " · ".join(text for text in shown if text) or None


def tool_display(name: str, tool_input) -> tuple[str, object]:
    """The name and input a tool line is drawn from. A `run_command`'s command line is cut
    to `command_line_shown`; a `read_file` / `view_file` of `skills/<name>/SKILL.md` is
    the Skill line a Claude window shows (agy has no skill tool); every other call shows
    `_short_detail`, or its name alone. The full command stays on the tool entry (`/kill`
    matches it), and the permission request shows the whole call."""
    if not isinstance(tool_input, dict):
        return name, tool_input
    if name == JOB_TOOL:
        shown = command_line_shown(tool_input)
        return name, {"CommandLine": shown} if shown else tool_input
    if name in READ_TOOLS:
        path = tool_input.get("AbsolutePath") or tool_input.get("Path")
        match = _SKILL_PATH_RE.search(path) if isinstance(path, str) else None
        if match:
            return "Skill", {"skill": match.group(1)}
    detail = _short_detail(name, tool_input)
    return name, {"detail": detail} if detail else {}


def _tool_end(state: StreamState, tool_id: str, tool: dict, status: str, update: dict) -> list:
    tool["status"] = status
    if tool_id in state.denied:
        output = DENIED
    else:
        output = _tool_output(update) if status == "failed" else ""
    denied = (tool["command"] or tool["label"]) if tool_id in state.denied else None
    out = [ToolEnd(tool_id, status, output, denied)]
    if tool["job"]:
        out.append(JobEnded(tool_id, "✓" if status == "completed" else "✗"))
    return out


def update_events(state: StreamState, update: dict) -> list:
    """One `session/update` `update` → its neutral events."""
    kind = update.get("sessionUpdate")
    if kind == "agent_message_chunk":
        return _stream(state, "text", TextDelta(_content_text(update)), _chunk_step(update))
    if kind == "agent_thought_chunk":
        return _stream(state, "thinking", ThoughtDelta(_content_text(update)), _chunk_step(update))
    if kind == "usage_update":
        return [Usage(context_used=update.get("used"), context_size=update.get("size"))]
    if kind == "session_info_update" and update.get("title"):
        return [Title(update["title"])]
    if kind not in ("tool_call", "tool_call_update"):
        return []
    tool_id = update.get("toolCallId") or ""
    status = update.get("status") or ""
    tool = state.tools.get(tool_id)
    out: list = []
    if tool is None:
        out += close_block(state)
        tool_input = _tool_input(update)
        args = tool_input if isinstance(tool_input, dict) else {}
        name = update.get("name") or update.get("title") or "tool"
        tool = {
            "name": name,
            "label": args.get("toolSummary") or update.get("title") or name,
            "command": args.get("CommandLine"),
            "status": status,
            "background": False,
            "job": False,
        }
        state.tools[tool_id] = tool
        if name == JOB_TOOL and status not in _ENDED:
            claim_pending_background(state, tool)
        out.append(ToolStart(tool_id, *tool_display(name, tool_input)))
    if status in _ENDED and tool["status"] not in _ENDED:
        out += _tool_end(state, tool_id, tool, status, update)
    elif status:
        tool["status"] = status
    return out


def running_jobs(state: StreamState) -> list:
    """At a turn's end: every `run_command` call still running becomes a job."""
    out = []
    for tool_id, tool in state.tools.items():
        if tool["name"] == JOB_TOOL and not tool["job"] and tool["status"] not in _ENDED:
            tool["job"] = True
            out.append(JobStarted(tool_id, tool["label"]))
    return out


def forget_ended(state: StreamState) -> None:
    """At a turn's end: drop every ended tool call, a job whose end has arrived included
    (a running job stays until its own end)."""
    state.tools = {
        tool_id: tool for tool_id, tool in state.tools.items() if tool["status"] not in _ENDED
    }
    state.denied &= set(state.tools)
    state.pending_background = []


# ── Transcript steps ───────────────────────────────────────────────


def parse_steps(raw: str) -> list[dict]:
    """New transcript lines → their steps (a line that is not JSON is skipped)."""
    steps = []
    for line in raw.splitlines():
        try:
            step = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(step, dict):
            steps.append(step)
    return steps


def step_events(step: dict) -> list:
    """A model step's output tokens (the step's own count; ACP sends none per step)."""
    if step.get("type") == "PLANNER_RESPONSE" and isinstance(step.get("output_tokens"), int):
        return [StepStart(), Usage(output_tokens=step["output_tokens"])]
    return []


def wake_end(step: dict) -> str | None:
    """The turn end a step marks when no prompt is outstanding: `end_turn` for a
    `PLANNER_RESPONSE` with no `tool_calls`, `error` for an error step, else None."""
    if step.get("type") == "ERROR_MESSAGE" or step.get("status") == "ERROR":
        return "error"
    if step.get("type") == "PLANNER_RESPONSE" and not step.get("tool_calls"):
        return "end_turn"
    return None


def is_background_task(step: dict) -> bool:
    """A transcript step that shows a command running in the background: a `GENERIC`
    step with status `RUNNING` whose text says so (a timer or a recurring schedule is no
    command)."""
    content = step.get("content") or ""
    return (
        step.get("type") == "GENERIC"
        and step.get("status") == "RUNNING"
        and BACKGROUND_TASK in content
        and _SCHEDULE_TASK_RE.search(content) is None
    )


def task_command(step: dict) -> str | None:
    """The command a background-task step names (its `Task Description` line)."""
    match = _TASK_COMMAND_RE.search(step.get("content") or "")
    return match.group(1) if match else None


def _mark_background(state: StreamState, tool: dict) -> None:
    """The one place a command gets its background mark."""
    tool["background"] = True
    state.marked = True


def _same_command(tool: dict, command: str | None) -> bool:
    return command is not None and (tool["command"] or "").strip() == command.strip()


def note_background_task(state: StreamState, command: str | None = None) -> None:
    """The transcript showed a command running in the background, named `command`: the
    running, unmarked `run_command` of that command is it; when none is, the oldest one
    (a command the step spells differently). The named command is also kept for a call
    still to start, and with no running call at all it is the only mark."""
    candidates = [
        t
        for t in state.tools.values()
        if t["name"] == JOB_TOOL and t["status"] not in _ENDED and not t["background"]
    ]
    exact = next((t for t in candidates if _same_command(t, command)), None)
    tool = exact or next(iter(candidates), None)
    if tool is not None:
        _mark_background(state, tool)
    if exact is None and (tool is None or command is not None):
        state.pending_background.append(command)  # the named call may still come


def claim_pending_background(state: StreamState, tool: dict) -> None:
    """A `run_command` starts: it is the background one a task step named before its call
    came when its command is that step's (a different command does not take it)."""
    for index, command in enumerate(state.pending_background):
        if command is None or _same_command(tool, command):
            del state.pending_background[index]
            _mark_background(state, tool)
            return


def has_running_command(state: StreamState) -> bool:
    """Whether a `run_command` is still running in the background, as both streams say:
    ACP has not ended it and the transcript showed its background task. agy 1.6 holds
    the reply of every prompt until each such command ends; a synchronous command whose
    end update lags the transcript is not one."""
    return any(
        t["name"] == JOB_TOOL and t["background"] and t["status"] not in _ENDED
        for t in state.tools.values()
    )


def has_unmarked_command(state: StreamState) -> bool:
    """Whether ACP shows a `run_command` running that the transcript has not shown in the
    background: a synchronous one whose end update lags, or one whose mark is still to come."""
    return any(
        t["name"] == JOB_TOOL and not t["background"] and t["status"] not in _ENDED
        for t in state.tools.values()
    )


def has_running_schedule(state: StreamState) -> bool:
    """Whether a timer or a recurring schedule still runs. agy replies at once when the
    call says `IsDaemon`, so no held reply shows that one."""
    return any(
        t["name"] == SCHEDULE_TOOL and t["status"] not in _ENDED for t in state.tools.values()
    )


def is_answer_step(step: dict) -> bool:
    """A model step that answers: a `PLANNER_RESPONSE` with content and no `tool_calls`."""
    return (
        step.get("type") == "PLANNER_RESPONSE"
        and not step.get("tool_calls")
        and bool((step.get("content") or "").strip())
    )


def held_answer(step: dict, state: StreamState) -> bool:
    """Whether a transcript step is the answer of a turn whose prompt reply agy holds: an
    answer step while a `run_command` still runs in the background."""
    return is_answer_step(step) and has_running_command(state)


def end_step(state: StreamState, step_index) -> None:
    """A transcript step settled a turn or ended a wake turn: its chunks, streaming on,
    are late."""
    if isinstance(step_index, int):
        state.settled_step = max(state.settled_step, step_index)


def answer_block(state: StreamState, step_index: int | None, content: str) -> list:
    """The turn's answer step as its closing text block: the live block when it streams
    this step (its text then replaced by the transcript's whole content), else the live
    block closes on its own and the answer follows it; the step's later chunks are
    dropped."""
    out = [] if state.live == "text" and state.step in (None, step_index) else close_block(state)
    state.live, state.step = None, None
    end_step(state, step_index)
    return out + [BlockDone("text", content), MessageDone()]


def wakes_agy(step: dict) -> bool:
    """Whether a step is the message a background task or a subagent sent agy (a
    `SYSTEM_MESSAGE` with a sender): agy always goes on after it, in the running turn or,
    when idle, in one of its own."""
    return step.get("type") == "SYSTEM_MESSAGE" and bool(
        _TASK_MESSAGE_RE.search(step.get("content") or "")
    )


def _decoded_args(args) -> dict:
    """A transcript tool call's args, each value JSON-decoded when it is JSON text."""
    if not isinstance(args, dict):
        return {}
    out = {}
    for key, value in args.items():
        try:
            out[key] = json.loads(value) if isinstance(value, str) else value
        except json.JSONDecodeError:
            out[key] = value
    return out


def mirror_parse(raw: str) -> tuple[list[str], list[str], list[tuple[str, str]], bool]:
    """New transcript lines -> ([user]/[cli] messages, tool lines, images (none: the
    transcript holds no image data), whether the tail is mid-turn)."""
    out: list[str] = []
    tools: list[str] = []
    in_flight = False
    for step in parse_steps(raw):
        kind = step.get("type")
        if kind == "USER_INPUT":
            match = _USER_REQUEST_RE.search(step.get("content") or "")
            text = (match.group(1) if match else step.get("content") or "").strip()
            if text:
                out.append(f"[user] {text}")
            in_flight = True
        elif kind == "PLANNER_RESPONSE":
            calls = step.get("tool_calls") or []
            for call in calls:
                tools.append(
                    tool_line(
                        *tool_display(call.get("name", "tool"), _decoded_args(call.get("args")))
                    )
                )
            text = (step.get("content") or "").strip()
            if text and not calls:
                out.append(f"[cli] {text}")
            in_flight = bool(calls)
        elif wake_end(step) == "error":
            in_flight = False
    return out, tools, [], in_flight


# ── Quota (`agy --output-format json -p=/usage`) ───────────────────

_GROUP_MODELS = "Models within this group:"
_WINDOWS = {"5h": "five_hour", "weekly": "seven_day"}


def usage_groups(payload: dict) -> list[dict]:
    """The `/usage` JSON's quota groups (`command.data.groups`), or [] when absent."""
    data = (payload.get("command") or {}).get("data") or {}
    groups = data.get("groups")
    return [g for g in groups if isinstance(g, dict)] if isinstance(groups, list) else []


_EFFORT_SUFFIX = re.compile(r"\s*\((?:Low|Medium|High|XHigh)\)$")


def _group_models(group: dict) -> list[str]:
    """The model names a group's description lists (`Models within this group: a, b`)."""
    text = group.get("description") or ""
    if _GROUP_MODELS not in text:
        return []
    listed = text.split(_GROUP_MODELS, 1)[1]
    return [name.strip() for name in listed.split(",") if name.strip()]


def model_quota(groups: list[dict], model_name: str | None) -> dict | None:
    """The quota of the group naming `model_name` (a model option's display name) — by its
    own name or in its description's model list, the name as given or without a trailing
    effort label (`GPT-OSS 120B (Medium)` is listed as `GPT-OSS 120B`) — as the
    status-line quota (`five_hour` / `seven_day` used fractions, `status` `limited` when
    a bucket has nothing left); None when no group names the model."""
    names = [model_name, _EFFORT_SUFFIX.sub("", model_name)] if model_name else []
    group = next(
        (g for name in names for g in groups if g.get("name") == name or name in _group_models(g)),
        None,
    )
    if group is None:
        return None
    out: dict = {"status": "allowed"}
    for bucket in group.get("buckets") or []:
        key = _WINDOWS.get(bucket.get("window"))
        remaining = bucket.get("remaining_fraction")
        if key is None or not isinstance(remaining, (int, float)):
            continue
        out[key] = 1 - remaining
        if remaining <= 0:
            out["status"] = "limited"
    return out
