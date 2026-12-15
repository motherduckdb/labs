"""Trace-investigation agent whose data tools proxy the MotherDuck context MCP.

Two arms, one loop:

  baseline: list_tables, list_columns, query (MCP)          + submit_answer
  guides:   the same plus list_guides, get_guide (MCP)      + submit_answer

The system prompt is a small shared preamble plus the always-on skill
(`skill/SKILL.md`). The skill's guides-only block (between the
`guides-arm:start` / `guides-arm:end` markers) is stripped for baseline and, for
guides, filled with the pre-seeded topic map. That block is the only difference
between the two arms' system prompts.

The user message is upstream's question prompt (location line swapped for our
table) plus the case's answer schema. `submit_answer` validates the object
against that schema and returns the errors so the agent can retry; the first
valid submission is latched and ends the run (no extra model turn).

Provider/usage/caching machinery is ported from agentic-sql-context-mcp, with
reasoning-token and request counts added.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agents import (
    Agent,
    Model,
    ModelProvider,
    ModelSettings,
    OpenAIChatCompletionsModel,
    Runner,
    ToolsToFinalOutputResult,
    function_tool,
)
from agents.exceptions import MaxTurnsExceeded
from agents.run import RunConfig
from jsonschema import Draft202012Validator
from openai import AsyncOpenAI

from src.mcp_client import ARM_MCP_TOOLS, MCPResult, MCPSession

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = REPO_ROOT / "skill" / "SKILL.md"

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
AGENT_NAME = "atm-trace"

ARMS = ("baseline", "guides")
# The agent's tool list per arm, in order. Keep in sync with mcp_client.ARM_MCP_TOOLS.
ARM_TOOLS: dict[str, tuple[str, ...]] = {
    "baseline": ("list_tables", "list_columns", "query", "submit_answer"),
    "guides": ("list_guides", "get_guide", "list_tables", "list_columns", "query", "submit_answer"),
}

GUIDES_START = "<!-- guides-arm:start -->"
GUIDES_END = "<!-- guides-arm:end -->"
GUIDE_TOPICS_PLACEHOLDER = "{{GUIDE_TOPICS}}"
_GUIDES_BLOCK = re.compile(re.escape(GUIDES_START) + r".*?" + re.escape(GUIDES_END) + r"\n*", re.DOTALL)


# ---------------------------------------------------------------------------
# OpenRouter provider + per-task usage
# ---------------------------------------------------------------------------


def _add_anthropic_cache_breakpoints(messages: list) -> list:
    """Mark the system message and the last message with cache_control."""
    if not messages:
        return messages
    system_idx = next((i for i, m in enumerate(messages) if m.get("role") == "system"), None)
    last_idx = len(messages) - 1
    return [
        _with_cache_control(m) if i in (system_idx, last_idx) else m
        for i, m in enumerate(messages)
    ]


def _with_cache_control(msg: dict) -> dict:
    content = msg.get("content")
    if isinstance(content, str):
        return {
            **msg,
            "content": [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}],
        }
    if isinstance(content, list) and content:
        blocks = list(content)
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
        return {**msg, "content": blocks}
    return msg


@dataclass
class Usage:
    """Per-question usage accumulator (summed across retry attempts)."""

    cost_usd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    requests: int = 0


_usage_var: contextvars.ContextVar[Usage | None] = contextvars.ContextVar("atm_usage", default=None)
_thinking_var: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "atm_thinking", default=None
)


def _int_attr(obj: Any, name: str) -> int:
    value = getattr(obj, name, None) if obj is not None else None
    if value is None and isinstance(obj, dict):
        value = obj.get(name)
    return int(value) if isinstance(value, (int, float)) else 0


def accumulate_usage(cur: Usage, usage: Any) -> None:
    """Add one OpenRouter chat-completion `usage` block to `cur`."""
    cur.requests += 1
    if usage is None:
        return
    cost = getattr(usage, "cost", None)
    if isinstance(cost, (int, float)):
        cur.cost_usd += float(cost)
    cur.prompt_tokens += _int_attr(usage, "prompt_tokens")
    cur.completion_tokens += _int_attr(usage, "completion_tokens")
    cur.cached_tokens += _int_attr(getattr(usage, "prompt_tokens_details", None), "cached_tokens")
    reasoning = _int_attr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens")
    if not reasoning:  # some endpoints report it top-level
        reasoning = _int_attr(usage, "reasoning_tokens")
    cur.reasoning_tokens += reasoning


class OpenRouterProvider(ModelProvider):
    """ModelProvider routing through OpenRouter; one shared client, per-task
    usage and thinking callbacks on contextvars. Call `aclose()` when done."""

    def __init__(self, api_key: str | None = None, reasoning_effort: str | None = "max") -> None:
        self._client = AsyncOpenAI(
            base_url=OPENROUTER_BASE_URL,
            api_key=api_key or os.environ.get("OPENROUTER_API_KEY", ""),
            default_headers={
                "HTTP-Referer": "https://github.com/motherduckdb/labs",
                "X-Title": "agentic-trace-context-mcp",
            },
            max_retries=8,
            timeout=180.0,
        )
        self.reasoning_effort = reasoning_effort
        self._wrap_client_for_tracking()

    async def aclose(self) -> None:
        await self._client.close()

    def _wrap_client_for_tracking(self) -> None:
        original_create = self._client.chat.completions.create

        async def tracked_create(*args, **kwargs):
            extra_body = dict(kwargs.get("extra_body") or {})
            extra_body.setdefault("usage", {"include": True})
            if self.reasoning_effort:
                extra_body.setdefault("reasoning", {"effort": self.reasoning_effort})
            kwargs["extra_body"] = extra_body
            model = str(kwargs.get("model") or "")
            if "anthropic" in model or "claude" in model:
                kwargs["messages"] = _add_anthropic_cache_breakpoints(kwargs.get("messages") or [])
            response = await original_create(*args, **kwargs)
            on_thinking = _thinking_var.get()
            if on_thinking is not None:
                try:
                    for choice in getattr(response, "choices", []) or []:
                        msg = getattr(choice, "message", None)
                        thinking = getattr(msg, "reasoning", None) if msg is not None else None
                        if not thinking and msg is not None:
                            parts = []
                            for d in getattr(msg, "reasoning_details", None) or []:
                                text = getattr(d, "text", None) or (
                                    d.get("text") if isinstance(d, dict) else None
                                )
                                if text:
                                    parts.append(text)
                            thinking = "\n".join(parts) if parts else None
                        if thinking:
                            on_thinking(thinking)
                except Exception:  # noqa: BLE001, S110 — display-only; never break the run.
                    pass
            cur = _usage_var.get()
            if cur is not None:
                accumulate_usage(cur, getattr(response, "usage", None))
            return response

        self._client.chat.completions.create = tracked_create

    def get_model(self, model_name: str | None) -> Model:
        return OpenAIChatCompletionsModel(
            model=model_name or "thinkingmachines/inkling-2-small",
            openai_client=self._client,
        )


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

_BASE_SYSTEM_PROMPT = """You are an expert trace analyst. You answer investigation questions about recorded support-agent conversations by querying a MotherDuck database with SQL via tools.

**Database:** {database} (MotherDuck, DuckDB SQL). The data is in `{database}.main.spans`.

Data tools:
- `list_tables` — list tables/views.
- `list_columns` — describe one table's columns, with their comments.
- `query` — run a read-only SELECT (shows up to 50 rows).
- `submit_answer` — submit the final answer: one JSON object matching the question's answer schema. Every run MUST end with a valid submission; an unsubmitted run scores zero.

Follow the skill below exactly.

============================== SKILL ==============================
{skill}
===================================================================
"""

_ANSWER_SCHEMA_SUFFIX = (
    "\n\nSubmit the answer by calling submit_answer with one JSON object matching this "
    "exact schema. "
)


def guide_topics_markdown(topics: list[tuple[str, list[str]]]) -> str:
    """Render [(topic, [guide titles])] as the skill's pre-seeded topic map."""
    if not topics:
        return "- (no guide topics configured)"
    lines = []
    for topic, titles in topics:
        listed = "; ".join(titles)
        lines.append(f"- `{topic}`" + (f" — {listed}" if listed else ""))
    return "\n".join(lines)


def load_skill(arm: str, guide_topics: str | None = None, skill_text: str | None = None) -> str:
    """The always-on skill for `arm`.

    baseline: the guides block is removed entirely (markers included).
    guides:   the markers are removed and the topic placeholder is filled.
    """
    if arm not in ARMS:
        raise ValueError(f"Unknown arm {arm!r}")
    text = skill_text if skill_text is not None else SKILL_PATH.read_text()
    if GUIDES_START not in text or GUIDES_END not in text:
        raise ValueError("skill is missing the guides-arm markers")
    if arm == "baseline":
        return _GUIDES_BLOCK.sub("", text)
    if guide_topics is None:
        raise ValueError("the guides arm needs the guide topic map")
    text = text.replace(GUIDES_START + "\n", "").replace(GUIDES_END + "\n", "")
    text = text.replace(GUIDES_START, "").replace(GUIDES_END, "")
    return text.replace(GUIDE_TOPICS_PLACEHOLDER, guide_topics)


def build_system_prompt(database: str, skill_text: str) -> str:
    return _BASE_SYSTEM_PROMPT.format(database=database, skill=skill_text)


def build_user_prompt(question_prompt: str, schema: dict) -> str:
    """Upstream question prompt + the answer schema (compact JSON)."""
    return question_prompt + _ANSWER_SCHEMA_SUFFIX + json.dumps(schema, separators=(",", ":"))


# ---------------------------------------------------------------------------
# Run state, submission
# ---------------------------------------------------------------------------


@dataclass
class RunState:
    """Mutable state captured during one question (across retry attempts)."""

    schema: dict
    mcp: MCPSession | None = None
    answer: dict | None = None
    answer_json: str | None = None
    submitted: bool = False
    submit_attempts: int = 0
    tool_calls: list[dict] = field(default_factory=list)
    submission_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    on_tool_call: Callable[[dict], None] | None = None
    max_turns: int = 40
    # Model turns are counted from Usage.requests (what Runner's max_turns caps),
    # relative to the start of the current attempt; set by run_agent.
    usage_ref: Any = None
    requests_base: int = 0

    def turns_used(self) -> int:
        if self.usage_ref is None:
            return len(self.tool_calls)
        return self.usage_ref.requests - self.requests_base

    def record(self, call: dict) -> None:
        self.tool_calls.append(call)
        call.setdefault("turn", self.turns_used())
        call.setdefault("max_turns", self.max_turns)
        if self.on_tool_call is not None:
            try:
                self.on_tool_call(call)
            except Exception:  # noqa: BLE001, S110 — display-only; never break the run.
                pass

    # --- MCP accounting (computed from the recorded calls) ---
    def mcp_calls(self) -> list[dict]:
        return [c for c in self.tool_calls if c.get("mcp")]

    def mcp_stats(self) -> dict:
        calls = self.mcp_calls()
        by_tool: dict[str, int] = {}
        for c in calls:
            by_tool[c["tool"]] = by_tool.get(c["tool"], 0) + 1
        return {
            "mcp_calls": len(calls),
            "mcp_calls_by_tool": by_tool,
            "mcp_response_bytes": sum(int(c.get("bytes") or 0) for c in calls),
            "mcp_errors": sum(1 for c in calls if c.get("error")),
            "mcp_transport_errors": sum(1 for c in calls if c.get("transport_error")),
        }


_COUNTDOWN_THRESHOLD = 5


def _budget_suffix(state: RunState) -> str:
    remaining = state.max_turns - state.turns_used()
    if 0 < remaining <= _COUNTDOWN_THRESHOLD:
        return (
            f"\n\n[{remaining} turn{'s' if remaining != 1 else ''} remaining — "
            f"submit your best-effort answer now if uncertain.]"
        )
    if remaining <= 0:
        return "\n\n[0 turns remaining — submit immediately.]"
    return ""


_FENCE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL)
_MAX_SCHEMA_ERRORS = 10


def parse_and_validate(answer_json: Any, schema: dict) -> tuple[dict | None, list[str]]:
    """Parse the submitted JSON text and validate it against `schema`.

    Returns (object, []) when valid, else (None, [error, ...]).
    """
    value: Any = answer_json
    if isinstance(value, str):
        text = value.strip()
        fenced = _FENCE.match(text)
        if fenced:
            text = fenced.group(1).strip()
        try:
            value = json.loads(text)
        except ValueError as exc:
            return None, [f"answer_json is not valid JSON: {exc}"]
        if isinstance(value, str):  # double-encoded
            try:
                value = json.loads(value)
            except ValueError:
                pass
    if not isinstance(value, dict):
        return None, [f"answer_json must be a JSON object, got {type(value).__name__}"]
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(value), key=lambda e: list(e.absolute_path))
    if not errors:
        return value, []
    messages = []
    for err in errors[:_MAX_SCHEMA_ERRORS]:
        path = "$" + "".join(
            f"[{p}]" if isinstance(p, int) else f".{p}" for p in err.absolute_path
        )
        messages.append(f"{path}: {err.message}")
    if len(errors) > _MAX_SCHEMA_ERRORS:
        messages.append(f"... and {len(errors) - _MAX_SCHEMA_ERRORS} more errors")
    return None, messages


async def submit(state: RunState, answer_json: Any) -> str:
    """The body of the submit_answer tool: validate, latch on success."""
    async with state.submission_lock:
        if state.submitted:
            return "ERROR: an answer was already submitted."
        start_time, start_perf = _tool_timing_start()
        state.submit_attempts += 1
        obj, errors = parse_and_validate(answer_json, state.schema)
        raw = answer_json if isinstance(answer_json, str) else json.dumps(answer_json)
        if errors:
            state.record(
                _with_tool_timing(
                    {"tool": "submit_answer", "answer_json": raw, "error": "; ".join(errors)},
                    start_time,
                    start_perf,
                )
            )
            return (
                "The answer was NOT recorded; it does not match the answer schema:\n- "
                + "\n- ".join(errors)
                + "\nFix these and call submit_answer again."
                + _budget_suffix(state)
            )
        state.submitted = True
        state.answer = obj
        state.answer_json = json.dumps(obj)
        state.record(
            _with_tool_timing(
                {"tool": "submit_answer", "answer_json": state.answer_json}, start_time, start_perf
            )
        )
        return "Submitted."


def _stop_after_submission(state: RunState):
    """tool_use_behavior: end the run as soon as a valid answer is latched."""

    def behavior(_ctx, _results) -> ToolsToFinalOutputResult:
        if state.submitted:
            return ToolsToFinalOutputResult(is_final_output=True, final_output="submitted")
        return ToolsToFinalOutputResult(is_final_output=False, final_output=None)

    return behavior


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def _tool_timing_start() -> tuple[str, float]:
    return datetime.now(UTC).isoformat(), time.perf_counter()


def _with_tool_timing(call: dict, start_time: str, start_perf: float) -> dict:
    call["start_time"] = start_time
    call["end_time"] = datetime.now(UTC).isoformat()
    call["duration_ms"] = int((time.perf_counter() - start_perf) * 1000)
    return call


def _attach_tool_timings(messages: list, tool_calls: list[dict]) -> list:
    """Add per-tool timing fields to trace messages (matched by name, in order)."""
    timed = [c for c in tool_calls if c.get("start_time") and c.get("duration_ms") is not None]
    if not messages or not timed:
        return messages
    used: set[int] = set()

    def pop_timing(name: str | None) -> dict | None:
        for idx, call in enumerate(timed):
            if idx not in used and name and call.get("tool") == name:
                used.add(idx)
                return call
        for idx, call in enumerate(timed):
            if idx not in used:
                used.add(idx)
                return call
        return None

    def apply_timing(target: dict, timing: dict) -> None:
        for key in ("start_time", "end_time", "duration_ms"):
            target.setdefault(key, timing.get(key))

    pending: dict[str, tuple[str | None, dict]] = {}
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("type") == "function_call":
            call_id = str(msg.get("call_id") or msg.get("id") or "")
            if call_id:
                pending[call_id] = (msg.get("name"), msg)
        elif msg.get("type") == "function_call_output":
            name, call_msg = pending.pop(str(msg.get("call_id") or ""), (None, {}))
            timing = pop_timing(name)
            if timing:
                if call_msg:
                    apply_timing(call_msg, timing)
                apply_timing(msg, timing)
    return messages


_QUERY_DISPLAY_ROW_CAP = 50
# Applied to every tool output the model sees (both arms): one oversized result
# (e.g. 50 rows of full message JSON) should not flood the context window.
TOOL_OUTPUT_CHAR_CAP = 30_000


def _cap(text: str, cap: int = TOOL_OUTPUT_CHAR_CAP) -> str:
    if len(text) <= cap:
        return text
    return (
        text[:cap]
        + f"\n... [output truncated: {len(text) - cap} more characters. Select fewer "
        "columns/rows or aggregate in SQL.]"
    )


def format_query_display(result: MCPResult, row_cap: int = _QUERY_DISPLAY_ROW_CAP) -> str:
    """Render an MCP query result as a compact pipe-delimited table."""
    rows = result.rows
    if rows is None:
        return result.text
    if not rows:
        return "(no rows)"
    columns = None
    try:
        parsed = json.loads(result.text)
        if isinstance(parsed, dict):
            columns = parsed.get("columns")
    except (ValueError, TypeError):
        columns = None
    lines: list[str] = []
    if columns:
        lines.append(" | ".join(str(c.get("name", c)) if isinstance(c, dict) else str(c) for c in columns))
    for r in rows[:row_cap]:
        cells = r if isinstance(r, (list, tuple)) else [r]
        lines.append(" | ".join(
            json.dumps(v) if isinstance(v, (dict, list)) else str(v) for v in cells
        ))
    if len(rows) > row_cap:
        lines.append(f"... ({len(rows) - row_cap} more rows not shown)")
    return "\n".join(lines)


async def _mcp_tool(
    state: RunState,
    tool: str,
    args: dict,
    record_args: dict,
    render: Callable[[MCPResult], str] | None = None,
    summarize: Callable[[MCPResult], dict] | None = None,
) -> str:
    """Run one MCP call, record it (with response bytes), return the model-visible text."""
    start_time, start_perf = _tool_timing_start()
    call: dict = {"tool": tool, "mcp": True, **record_args}
    if state.mcp is None:
        raise RuntimeError("RunState has no MCP session")
    try:
        result = await state.mcp.call_tool(tool, args)
    except Exception as e:  # noqa: BLE001 — transport/protocol failure goes back to the model.
        call.update(error=f"{type(e).__name__}: {e}", transport_error=not isinstance(e, ValueError))
        state.record(_with_tool_timing(call, start_time, start_perf))
        return f"ERROR: {e}" + _budget_suffix(state)
    if result.local:  # refused before any request: not an MCP call, no bytes
        call.update(mcp=False, local_refusal=True)
    else:
        call["bytes"] = result.nbytes
    if result.is_error:
        call["error"] = result.text[:2000]
        state.record(_with_tool_timing(call, start_time, start_perf))
        return _cap(f"ERROR: {result.text}") + _budget_suffix(state)
    if summarize is not None:
        call.update(summarize(result))
    shown = render(result) if render is not None else result.text
    call["shown_chars"] = len(shown)
    state.record(_with_tool_timing(call, start_time, start_perf))
    return _cap(shown) + _budget_suffix(state)


def make_tools(state: RunState, arm: str) -> list:
    """The agent's tools for `arm` (see ARM_TOOLS)."""
    if arm not in ARMS:
        raise ValueError(f"Unknown arm {arm!r}")

    @function_tool
    async def list_guides(topic: str) -> str:
        """List the guides under a topic: each has a `uuid`, title and one-line description.

        Read a guide's full text with `get_guide(uuid)`.
        """
        return await _mcp_tool(state, "list_guides", {"topic": topic}, {"topic": topic})

    @function_tool
    async def get_guide(uuid: str) -> str:
        """Read one guide's full markdown body by the `uuid` from a `list_guides` result."""
        return await _mcp_tool(state, "get_guide", {"uuid": uuid}, {"uuid": uuid})

    @function_tool
    async def list_tables() -> str:
        """List all tables and views in the database."""
        return await _mcp_tool(
            state, "list_tables", {}, {},
            summarize=lambda r: {"result_rows": len(r.rows or [])},
        )

    @function_tool
    async def list_columns(table: str) -> str:
        """Describe a table's columns (names, types, comments). Accepts `name`, `schema.name`, or `db.schema.name`."""
        return await _mcp_tool(
            state, "list_columns", {"table": table}, {"table": table},
            summarize=lambda r: {"cols": len(r.rows or [])},
        )

    @function_tool
    async def query(sql: str) -> str:
        """Run a read-only SELECT and return up to 50 rows as text."""
        return await _mcp_tool(
            state, "query", {"sql": sql}, {"sql": sql},
            render=format_query_display,
            summarize=lambda r: {"rows": len(r.rows) if r.rows is not None else None},
        )

    @function_tool
    async def submit_answer(answer_json: str) -> str:
        """Submit the final answer: one JSON object (as a string) matching the question's answer schema.

        Invalid answers are rejected with the validation errors so you can fix and resubmit.
        The first valid submission is final.
        """
        return await submit(state, answer_json)

    by_name = {
        "list_guides": list_guides,
        "get_guide": get_guide,
        "list_tables": list_tables,
        "list_columns": list_columns,
        "query": query,
        "submit_answer": submit_answer,
    }
    tools = [by_name[name] for name in ARM_TOOLS[arm]]
    mcp_names = {t.name for t in tools} - {"submit_answer"}
    assert mcp_names == set(ARM_MCP_TOOLS[arm]), "agent tools and MCP allowlist disagree"
    return tools


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


@dataclass
class AgentRun:
    hit_limit: bool
    raw_output: str
    messages: list | None = None  # Responses-API conversation trace (for controllog-viz)


_NUDGE = (
    "You have not submitted a valid answer yet (you either never called `submit_answer` "
    "or your submission failed validation). An unsubmitted run scores zero. Call "
    "`submit_answer` now with your best JSON answer matching the schema; explain anything "
    "you could not determine in the schema's free-text field."
)


def _is_max_turns(exc: BaseException) -> bool:
    return isinstance(exc, MaxTurnsExceeded)


async def run_agent(
    *,
    state: RunState,
    usage: Usage,
    arm: str,
    system_prompt: str,
    user_prompt: str,
    model: str,
    provider: OpenRouterProvider,
    max_turns: int = 40,
    temperature: float = 0.0,
    on_thinking: Callable[[str], None] | None = None,
) -> AgentRun:
    """Run the agent on one question. `state.mcp` must be set. `usage` and
    `state` are owned by the caller so spend and submissions survive a timeout
    or a retried transport failure. Safe to call concurrently with one provider."""
    state.max_turns = max_turns
    state.usage_ref = usage
    state.requests_base = usage.requests
    agent = Agent(
        name=AGENT_NAME,
        instructions=system_prompt,
        tools=make_tools(state, arm),
        model_settings=ModelSettings(temperature=temperature, max_tokens=16384),
        tool_use_behavior=_stop_after_submission(state),
    )
    usage_token = _usage_var.set(usage)
    thinking_token = _thinking_var.set(on_thinking)
    run_config = RunConfig(model=model, model_provider=provider, tracing_disabled=True)
    result: Any = None
    hit_limit = False
    raw_output = ""
    try:
        try:
            result = await Runner.run(agent, user_prompt, run_config=run_config, max_turns=max_turns)
            raw_output = str(getattr(result, "final_output", "") or "")
        except Exception as e:
            if _is_max_turns(e):
                hit_limit = True
            else:
                raise
        if (
            not state.submitted
            and not hit_limit
            and result is not None
            and state.turns_used() < max_turns
        ):
            try:
                follow_up = result.to_input_list() + [{"role": "user", "content": _NUDGE}]
                remaining = max(2, max_turns - state.turns_used())
                result = await Runner.run(agent, follow_up, run_config=run_config, max_turns=remaining)
                raw_output = str(getattr(result, "final_output", "") or "")
            except Exception as e:
                if _is_max_turns(e):
                    hit_limit = True
                else:
                    raise
    finally:
        _usage_var.reset(usage_token)
        _thinking_var.reset(thinking_token)

    messages: list | None = None
    try:
        if result is not None:
            messages = _attach_tool_timings(result.to_input_list(), state.tool_calls)
    except Exception:  # noqa: BLE001 — the trace is best-effort.
        messages = None
    return AgentRun(
        hit_limit=hit_limit and not state.submitted,
        raw_output=raw_output,
        messages=messages,
    )
