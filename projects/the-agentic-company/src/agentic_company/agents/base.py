"""The OpenRouter client and the structured-decision runner.

Every LLM call in the simulation goes through `AgentRunner.call_structured`,
which is responsible for three guarantees:

1. **The result is mechanically valid.** JSON-schema `response_format` is sent,
   but OpenRouter fronts providers whose structured-output support ranges from
   strict decoding to best-effort JSON, and none of them enforce numeric bounds
   (see `agents/schemas.py`) — Anthropic's implementation rejects a schema that
   even *mentions* `minimum`/`maximum`, or that composes with `oneOf`, which is
   why `sanitize_json_schema` rewrites what Pydantic emits into a shape the
   strictest provider accepts before it ever reaches the wire.
   So the schema is *also* stated in the prompt, and Pydantic validation after
   the fact is the real contract. A ValidationError is fed back to the model
   verbatim and the call is retried.
2. **Nothing is lost.** Every attempt — including the failed ones — lands in
   `ground_truth.llm_calls` with its request, response, token counts, latency
   and error. That table is what makes the run auditable and costable.
3. **The backend is swappable.** The runner talks to a `ChatBackend`, not to the
   `openai` package, so tests inject a canned-response backend and never touch
   the network.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Generic, Iterable, Protocol, TypeVar

import duckdb
from pydantic import BaseModel, ValidationError

from agentic_company.config import MODEL_ROLES, Settings
from agentic_company.state import append_run_log, transaction_is_usable

M = TypeVar("M", bound=BaseModel)
MAX_ADAPTIVE_OUTPUT_TOKENS = 64_000
MAX_OUTPUT_BUDGET_EXPANSIONS = 2
MAX_JSON_INTEGER_DIGITS = 128
MAX_PROVIDER_BACKOFF_SECONDS = 30.0


def _provider_retry_delay(attempt: int) -> float:
    """Bounded exponential delay before retrying a transient provider failure."""
    return min(MAX_PROVIDER_BACKOFF_SECONDS, 2.0 ** max(0, attempt - 1))

_TYPED_ACTION_INSTRUCTIONS = (
    "Every action claimed in `rationale` or `memo_summary` must also appear in "
    "its typed executable field. For list-backed actions, copy every affected "
    "identifier exactly from the briefing into that field. Words such as "
    "`all`, `other`, `remaining`, or `the rest` are not executable wildcards "
    "and do not replace the identifier list. If you are taking no typed action, "
    "explicitly defer or decline it and do not claim that it is approved, "
    "denied, launched, cancelled, expedited, or otherwise underway.\n"
)

# The seven company agents, in the canonical order used everywhere. The DM
# (Milestone 4) shares this machinery but is not one of them.
ROLES = (
    "ceo",
    "sales",
    "product",
    "marketing",
    "supply_chain",
    "warehouse",
    "finance",
)


@dataclass(frozen=True)
class LLMCallRecord:
    """One provider round trip, portable across a rolled-back day transaction."""

    llm_call_id: str
    sim_date: date
    agent_role: str
    model: str
    purpose: str
    request_json: str | None
    response_json: str | None
    finish_reason: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    error: str | None
    created_at: datetime


@dataclass(frozen=True)
class RunnerCacheSnapshot:
    """Read-only runner state carried into a worker call.

    The live DuckDB connection owns the durable versions of these caches. A
    worker receives a copy so provider fallbacks and learned output floors do
    not require it to touch the connection used by the day's transaction.
    """

    format_unsupported: frozenset[tuple[str, str]]
    format_checked: frozenset[tuple[str, str]]
    output_floors: tuple[tuple[tuple[str, str], int], ...]


@dataclass(frozen=True)
class StructuredCallResult(Generic[M]):
    """A validated result plus deferred audit rows from a worker call."""

    value: M
    call_id: str
    call_records: tuple[LLMCallRecord, ...]
    cache: RunnerCacheSnapshot


class AgentCallError(RuntimeError):
    """Raised when a structured call cannot be made valid within the retries."""

    def __init__(
        self,
        message: str,
        *,
        failed_call_records: tuple[LLMCallRecord, ...] = (),
    ) -> None:
        super().__init__(message)
        self.failed_call_records = failed_call_records


class LineStopped(RuntimeError):
    """An agent phase failed and the run stops until someone fixes it.

    The factory metaphor is the point. A degraded day still produces a full set
    of rows, so a run that quietly lost its DM for six weeks looks exactly like
    a healthy one in the published data — and the whole dataset is then subtly
    wrong in a way no downstream check can find. Stopping is louder and cheaper.

    The day that raised this is rolled back whole, so `sim.state` still points
    at the last day that completed and re-running `sim tick` re-executes the
    failed day from its start.
    """

    def __init__(self, sim_date: date, role: str, purpose: str, cause: BaseException):
        self.sim_date = sim_date
        self.role = role
        self.purpose = purpose
        self.cause = cause
        self.failed_call_records = (
            cause.failed_call_records
            if isinstance(cause, AgentCallError)
            else ()
        )
        super().__init__(
            f"Line stopped on {sim_date}: {role}/{purpose} failed: {cause}\n"
            "The day was rolled back. Fix the problem and re-run `sim tick` to "
            "resume from this day."
        )


def handle_agent_failure(
    settings: Settings,
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    role: str,
    purpose: str,
    exc: BaseException,
    *,
    degraded_note: str,
) -> None:
    """Record an agent-phase failure, then apply the configured error policy.

    Returns normally under `degrade` (the caller carries on with the previous
    period's levers) and raises `LineStopped` under `halt`.

    The run-log entry written here is rolled back along with the rest of the day
    when we halt — `run_tick` re-writes it after the rollback so the diagnosis
    survives. It is kept here anyway because under `degrade` nothing rolls back
    and this is the only record there is.
    """
    halting = settings.agents.on_error == "halt"
    # A DB-level failure has already aborted the transaction; logging into it
    # would raise TransactionException and replace the real diagnosis. There is
    # also nothing to degrade *into* — the day is unrecoverable — so halt with
    # the original error regardless of policy.
    if not transaction_is_usable(conn):
        raise LineStopped(sim_date, role, purpose, exc) from exc
    append_run_log(
        conn,
        sim_date,
        "ERROR" if halting else "WARN",
        f"agents.{role}",
        f"{purpose} failed — stopping the line" if halting else degraded_note,
        {"error": repr(exc), "purpose": purpose},
    )
    if halting:
        raise LineStopped(sim_date, role, purpose, exc) from exc


@dataclass
class LLMResponse:
    """One provider round-trip, normalised away from the OpenAI object graph."""

    content: str
    model: str
    finish_reason: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


class ChatBackend(Protocol):
    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        response_format: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMResponse: ...


# ---------------------------------------------------------------- backend


class OpenRouterBackend:
    """`openai.OpenAI` pointed at OpenRouter's OpenAI-compatible endpoint."""

    def __init__(self, settings: Settings) -> None:
        import openai

        api_key = os.environ.get(settings.openrouter.api_key_env)
        if not api_key:
            raise AgentCallError(
                f"{settings.openrouter.api_key_env} is not set — the agent layer "
                "cannot make LLM calls. Run with --no-agents for a rules-only tick."
            )
        self._client = openai.OpenAI(
            base_url=settings.openrouter.base_url,
            api_key=api_key,
            timeout=settings.agents.request_timeout_s,
            # OpenRouter app attribution — shows up in their logs/rankings.
            default_headers={
                "HTTP-Referer": "https://github.com/motherduckdb/the-agentic-company",
                "X-Title": "The Agentic Company",
            },
        )

    def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        response_format: dict[str, Any] | None,
        max_tokens: int,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format
        if reasoning_effort and reasoning_effort != "none":
            kwargs["extra_body"] = {"reasoning": {"effort": reasoning_effort}}
        completion = self._client.chat.completions.create(**kwargs)
        raw = completion.model_dump()

        choice = completion.choices[0] if completion.choices else None
        raw_choice = raw.get("choices", [{}])[0] if raw.get("choices") else {}
        message = choice.message if choice else None
        raw_message = raw_choice.get("message") or {}
        usage = completion.usage
        raw_usage = raw.get("usage") or {}
        content = (
            getattr(message, "content", None)
            if message is not None
            else raw_message.get("content")
        )
        return LLMResponse(
            content=content or "",
            model=completion.model or model,
            finish_reason=(
                getattr(choice, "finish_reason", None) if choice else None
            )
            or raw_choice.get("finish_reason"),
            input_tokens=(
                getattr(usage, "prompt_tokens", None) if usage else None
            )
            or raw_usage.get("prompt_tokens"),
            output_tokens=(
                getattr(usage, "completion_tokens", None) if usage else None
            )
            or raw_usage.get("completion_tokens"),
            raw=raw,
        )


# ---------------------------------------------------------------- runner


class AgentRunner:
    """Issues structured decision calls on behalf of a department agent."""

    def __init__(
        self,
        settings: Settings,
        backend: ChatBackend | None = None,
    ) -> None:
        self.settings = settings
        self._backend = backend
        self.max_attempts = settings.agents.max_attempts
        self.max_output_tokens = settings.agents.max_output_tokens
        self.verbose = settings.agents.verbose
        # (model, schema) pairs the provider refused to compile a grammar for.
        # Backed by `sim.schema_fallbacks` so the memo survives the process:
        # live pacing runs each tick as its own `sim tick`, so an in-process set
        # alone re-probes once per invocation forever.
        self._format_unsupported: set[tuple[str, str]] = set()
        self._format_checked: set[tuple[str, str]] = set()
        # (model, schema) -> completion budget that pair has been shown to need.
        # Backed by `sim.output_token_floors` for the same reason: an in-process
        # dict alone re-pays the truncated round trip once per `sim tick`.
        self._output_floors: dict[tuple[str, str], int] = {}

    @property
    def backend(self) -> ChatBackend:
        """Built on first use, so constructing a runner never needs an API key."""
        if self._backend is None:
            self._backend = OpenRouterBackend(self.settings)
        return self._backend

    def model_for(self, role: str) -> str:
        return self.settings.models.for_role(role)

    def _say(self, text: str) -> None:
        """The --verbose conversation stream. Console-only: stderr, so it can
        be watched or discarded independently of stdout's progress lines."""
        if self.verbose:
            print(text, file=sys.stderr, flush=True)

    # ------------------------------------------------ format-support memo

    def _format_is_usable(
        self,
        conn: duckdb.DuckDBPyConnection | None,
        key: tuple[str, str],
    ) -> bool:
        """Whether to send `response_format` for this (model, schema).

        Checked against `sim.schema_fallbacks` the first time a process asks
        about a pair, then cached either way. Without the table the probe costs
        one wasted 400 per `sim tick` invocation — which under live pacing is one
        per tick, forever.
        """
        if key in self._format_unsupported:
            return False
        if key in self._format_checked:
            return True
        if conn is None:
            self._format_checked.add(key)
            return True
        try:
            known = conn.execute(
                "SELECT 1 FROM sim.schema_fallbacks WHERE model = ? AND schema_name = ?",
                list(key),
            ).fetchone()
        except Exception:
            # An older database without the table: fall back to probing.
            self._format_checked.add(key)
            return True
        if known:
            self._format_unsupported.add(key)
            return False
        self._format_checked.add(key)
        return True

    def _remember_format_rejection(
        self,
        conn: duckdb.DuckDBPyConnection | None,
        key: tuple[str, str],
        exc: BaseException,
    ) -> None:
        self._format_unsupported.add(key)
        self._format_checked.discard(key)
        if conn is None:
            return
        try:
            conn.execute(
                "INSERT OR REPLACE INTO sim.schema_fallbacks "
                "(model, schema_name, reason, first_seen) VALUES (?, ?, ?, ?)",
                [*key, str(exc)[:500], datetime.now()],
            )
        except Exception:
            pass  # the in-process set still holds for the rest of this run

    # ------------------------------------------------ output-budget floor

    def _output_floor(
        self,
        conn: duckdb.DuckDBPyConnection | None,
        key: tuple[str, str],
    ) -> int:
        """The completion budget to open with for this (model, schema).

        A pair that has already truncated once starts at the budget that worked
        rather than rediscovering it. Reading the configured value as a lower
        bound means raising `max_output_tokens` in config still takes effect.
        """
        configured = self.max_output_tokens
        if key in self._output_floors:
            return max(configured, self._output_floors[key])
        if conn is None:
            self._output_floors[key] = configured
            return configured
        try:
            row = conn.execute(
                "SELECT max_output_tokens FROM sim.output_token_floors "
                "WHERE model = ? AND schema_name = ?",
                list(key),
            ).fetchone()
        except Exception:
            # An older database without the table: expand per call as before.
            self._output_floors[key] = configured
            return configured
        learned = int(row[0]) if row and row[0] else configured
        self._output_floors[key] = learned
        return max(configured, learned)

    def _remember_output_floor(
        self,
        conn: duckdb.DuckDBPyConnection | None,
        key: tuple[str, str],
        max_output_tokens: int,
        reason: str,
    ) -> None:
        self._output_floors[key] = max_output_tokens
        if conn is None:
            return
        try:
            conn.execute(
                "INSERT OR REPLACE INTO sim.output_token_floors "
                "(model, schema_name, max_output_tokens, reason, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [*key, max_output_tokens, reason[:500], datetime.now()],
            )
        except Exception:
            pass  # the in-process dict still holds for the rest of this run

    # ------------------------------------------------ parallel-call state

    def _cache_snapshot(self) -> RunnerCacheSnapshot:
        return RunnerCacheSnapshot(
            format_unsupported=frozenset(self._format_unsupported),
            format_checked=frozenset(self._format_checked),
            output_floors=tuple(sorted(self._output_floors.items())),
        )

    def _load_cache_snapshot(self, snapshot: RunnerCacheSnapshot) -> None:
        self._format_unsupported = set(snapshot.format_unsupported)
        self._format_checked = set(snapshot.format_checked)
        self._output_floors = dict(snapshot.output_floors)

    def prepare_parallel_cache(
        self,
        conn: duckdb.DuckDBPyConnection,
        requests: Iterable[tuple[str, type[BaseModel]]],
    ) -> RunnerCacheSnapshot:
        """Resolve durable runner caches before dispatching worker calls."""
        for role, response_model in requests:
            key = (self.model_for(role), response_model.__name__)
            self._format_is_usable(conn, key)
            self._output_floor(conn, key)
        return self._cache_snapshot()

    def merge_parallel_cache(
        self,
        conn: duckdb.DuckDBPyConnection,
        snapshot: RunnerCacheSnapshot,
    ) -> None:
        """Merge worker-learned provider hints on the main connection."""
        for key in snapshot.format_checked:
            self._format_checked.add(key)
        for key in snapshot.format_unsupported:
            if key not in self._format_unsupported:
                self._remember_format_rejection(
                    conn,
                    key,
                    RuntimeError("provider rejected structured response format in a parallel call"),
                )
        for key, value in snapshot.output_floors:
            current = self._output_floors.get(key, self.max_output_tokens)
            if value > current:
                self._remember_output_floor(
                    conn,
                    key,
                    value,
                    "learned during a parallel call",
                )

    # ------------------------------------------------------------ the call

    def call_structured(
        self,
        role: str,
        purpose: str,
        system: str,
        user_content: str,
        response_model: type[M],
        sim_date: date,
        conn: duckdb.DuckDBPyConnection,
    ) -> M:
        """Return a validated `response_model`, retrying on invalid output."""
        value, _call_id = self.call_structured_logged(
            role, purpose, system, user_content, response_model, sim_date, conn
        )
        return value

    def call_structured_logged(
        self,
        role: str,
        purpose: str,
        system: str,
        user_content: str,
        response_model: type[M],
        sim_date: date,
        conn: duckdb.DuckDBPyConnection,
    ) -> tuple[M, str]:
        """`call_structured`, plus the `ground_truth.llm_calls` id of the
        successful attempt — decisions cite it so a payload can be traced back
        to the exact request that produced it."""
        outcome = self._call_structured(
            role,
            purpose,
            system,
            user_content,
            response_model,
            sim_date,
            conn,
        )
        return outcome.value, outcome.call_id

    def call_structured_deferred(
        self,
        role: str,
        purpose: str,
        system: str,
        user_content: str,
        response_model: type[M],
        sim_date: date,
        cache: RunnerCacheSnapshot,
    ) -> StructuredCallResult[M]:
        """Run one call without touching the live transaction.

        The worker gets its own runner state. Provider retries remain
        sequential within this call, while the caller may dispatch several
        independent calls concurrently and persist their returned records on
        the main connection afterwards.
        """
        parent_backend = self.backend
        # The live OpenRouter client owns an HTTP transport; give each worker
        # its own transport. Test backends are intentionally shared so their
        # call ledger can observe the whole wave.
        worker_backend = (
            OpenRouterBackend(self.settings)
            if isinstance(parent_backend, OpenRouterBackend)
            else parent_backend
        )
        worker = AgentRunner(self.settings, backend=worker_backend)
        worker._load_cache_snapshot(cache)
        return worker._call_structured(
            role,
            purpose,
            system,
            user_content,
            response_model,
            sim_date,
            None,
        )

    def _call_structured(
        self,
        role: str,
        purpose: str,
        system: str,
        user_content: str,
        response_model: type[M],
        sim_date: date,
        conn: duckdb.DuckDBPyConnection | None,
    ) -> StructuredCallResult[M]:
        """Execute a validated call, optionally persisting each attempt."""
        model = self.model_for(role)
        reasoning_effort = self.settings.models.reasoning_for(role)
        schema = json_schema_for(response_model)
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": response_model.__name__,
                # Strict decoding rejects the open-ended `dict[str, float]`
                # fields in the lever models outright. Non-strict costs nothing:
                # Pydantic is the gate either way.
                "strict": False,
                "schema": schema,
            },
        }
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": (
                    f"{user_content}\n\n"
                    "---\n"
                    "Reply with a single JSON object and nothing else — no prose, no "
                    "code fence, no commentary. It must validate against this JSON "
                    "Schema, including every numeric bound stated in a field's "
                    "description. Where a schema branch fixes a field to a `const` "
                    "value, include that field and set it to exactly that value — it "
                    "is what identifies which branch you are using, and omitting it "
                    "makes the object impossible to interpret.\n"
                    f"{_TYPED_ACTION_INSTRUCTIONS}"
                    f"{json.dumps(schema)}"
                ),
            },
        ]
        base_messages = messages

        self._say(f"\n┌── {role}/{purpose} → {model} · {sim_date}")
        self._say(user_content)

        schema_key = (model, response_model.__name__)
        send_response_format = self._format_is_usable(conn, schema_key)
        errors: list[str] = []
        call_records: list[LLMCallRecord] = []
        failed_call_records: list[LLMCallRecord] = []
        attempt_max_tokens = self._output_floor(conn, schema_key)
        output_budget_expansions = 0
        attempt_limit = self.max_attempts
        attempt = 0
        validation_error_counts: dict[str, int] = {}
        pending_correction: str | None = None

        while attempt < attempt_limit:
            attempt += 1
            started = time.monotonic()
            call_id = f"LLM-{uuid.uuid4().hex[:12]}"
            request_json = {
                "model": model,
                "messages": messages,
                "response_format": response_format if send_response_format else None,
                "max_tokens": attempt_max_tokens,
                "reasoning_effort": reasoning_effort,
                "attempt": attempt,
            }
            try:
                call = dict(
                    model=model,
                    messages=messages,
                    response_format=response_format if send_response_format else None,
                    max_tokens=attempt_max_tokens,
                )
                # Test backends intentionally keep the small legacy protocol;
                # only the real OpenRouter backend needs the provider-specific
                # reasoning request field.
                if isinstance(self.backend, OpenRouterBackend):
                    call["reasoning_effort"] = reasoning_effort
                response = self.backend.complete(**call)
            except Exception as exc:  # provider/transport failure
                latency = int((time.monotonic() - started) * 1000)
                record = _log_call(
                    conn,
                    call_id,
                    sim_date,
                    role,
                    model,
                    purpose,
                    request_json,
                    None,
                    None,
                    None,
                    None,
                    latency,
                    repr(exc),
                )
                call_records.append(record)
                failed_call_records.append(record)
                errors.append(f"attempt {attempt}: transport error {exc!r}")
                self._say(
                    f"└── {role}/{purpose} attempt {attempt}: transport error {exc!r}"
                )
                if send_response_format and _looks_like_unsupported_format(exc):
                    # The provider will not decode against this schema. Drop
                    # `response_format` and rely on the schema already stated in
                    # the prompt, with Pydantic still enforcing the contract.
                    send_response_format = False
                    self._remember_format_rejection(conn, schema_key, exc)
                    continue
                if _is_transient_provider_error(exc) and attempt < attempt_limit:
                    delay = _provider_retry_delay(attempt)
                    self._say(
                        f"│   transient provider failure; retrying in {delay:.1f}s"
                    )
                    time.sleep(delay)
                continue

            provider_error = _provider_response_error(response)
            if provider_error is not None:
                latency = int((time.monotonic() - started) * 1000)
                record = _log_call(
                    conn,
                    call_id,
                    sim_date,
                    role,
                    model,
                    purpose,
                    request_json,
                    response.raw,
                    response.finish_reason,
                    response.input_tokens,
                    response.output_tokens,
                    latency,
                    f"provider error: {provider_error}",
                )
                call_records.append(record)
                failed_call_records.append(record)
                errors.append(f"attempt {attempt}: provider error: {provider_error}")
                self._say(
                    f"└── {role}/{purpose} attempt {attempt}: provider error: "
                    f"{provider_error}"
                )
                if (
                    _is_transient_provider_error(provider_error)
                    and attempt < attempt_limit
                ):
                    delay = _provider_retry_delay(attempt)
                    self._say(
                        f"│   transient provider failure; retrying in {delay:.1f}s"
                    )
                    time.sleep(delay)
                continue

            latency = int((time.monotonic() - started) * 1000)
            parse_error: str | None = None
            payload: Any = None
            try:
                payload = extract_json_object(response.content)
                value = response_model.model_validate(payload)
            except (ValidationError, ValueError) as exc:
                parse_error = _format_error(exc)
            else:
                record = _log_call(
                    conn,
                    call_id,
                    sim_date,
                    role,
                    model,
                    purpose,
                    request_json,
                    response.raw or {"content": response.content},
                    response.finish_reason,
                    response.input_tokens,
                    response.output_tokens,
                    latency,
                    None,
                )
                call_records.append(record)
                self._say(
                    f"├── {role}/{purpose} replied · {latency / 1000:.1f}s · "
                    f"{response.output_tokens or 0} output tokens"
                )
                self._say("\n".join(_verbose_markdown(payload)))
                self._say(f"└── {role}/{purpose} done")
                return StructuredCallResult(
                    value=value,
                    call_id=call_id,
                    call_records=tuple(call_records),
                    cache=self._cache_snapshot(),
                )

            provider_detail = _provider_response_detail(response, attempt_max_tokens)
            logged_error = f"{parse_error} [{provider_detail}]"
            record = _log_call(
                conn,
                call_id,
                sim_date,
                role,
                model,
                purpose,
                request_json,
                response.raw or {"content": response.content},
                response.finish_reason,
                response.input_tokens,
                response.output_tokens,
                latency,
                logged_error,
            )
            call_records.append(record)
            failed_call_records.append(record)
            errors.append(f"attempt {attempt}: {parse_error} [{provider_detail}]")
            self._say(
                f"├── {role}/{purpose} attempt {attempt} invalid, retrying:\n"
                f"{parse_error}\nProvider response: {provider_detail}"
            )
            if (
                _output_budget_exhausted(response, attempt_max_tokens)
                and attempt_max_tokens < MAX_ADAPTIVE_OUTPUT_TOKENS
                and output_budget_expansions < MAX_OUTPUT_BUDGET_EXPANSIONS
            ):
                next_max_tokens = min(
                    MAX_ADAPTIVE_OUTPUT_TOKENS,
                    max(attempt_max_tokens + 1, attempt_max_tokens * 2),
                )
                output_budget_expansions += 1
                attempt_limit += 1
                self._say(
                    f"│   output budget exhausted; expanding "
                    f"{attempt_max_tokens} → {next_max_tokens} tokens without "
                    "consuming a validation attempt (remembered for this "
                    f"{model}/{response_model.__name__} pair)"
                )
                self._remember_output_floor(
                    conn, schema_key, next_max_tokens, provider_detail
                )
                attempt_max_tokens = next_max_tokens
                messages = [
                    base_messages[0],
                    {
                        "role": "user",
                        "content": (
                            base_messages[1]["content"]
                            + "\n\nThe previous provider response exhausted its "
                            "output budget before producing a complete JSON object. "
                            "Start over and return one complete, concise object."
                            + (
                                "\n\nThe following validation correction from the "
                                "last complete draft is still mandatory:\n"
                                + pending_correction
                                if pending_correction
                                else ""
                            )
                        ),
                    },
                ]
                continue
            validation_error_counts[parse_error] = (
                validation_error_counts.get(parse_error, 0) + 1
            )
            correction = (
                "That response is not valid. Do not return the same object "
                "unchanged; correct the JSON itself.\n"
                f"{_TYPED_ACTION_INSTRUCTIONS}"
                "Fix these problems and reply with the corrected JSON object only:\n"
                f"{parse_error}"
            )
            pending_correction = correction
            if validation_error_counts[parse_error] > 1:
                # Replaying the same invalid draft in the conversation invites
                # the model to make a cosmetic edit and reproduce it. Start
                # clean from the authoritative briefing and schema instead.
                messages = [
                    base_messages[0],
                    {
                        "role": "user",
                        "content": (
                            base_messages[1]["content"]
                            + "\n\nA previous draft failed this exact contract "
                            "repeatedly. Start the object over from scratch.\n"
                            + correction
                        ),
                    },
                ]
            else:
                messages = [
                    *messages,
                    {"role": "assistant", "content": response.content},
                    {"role": "user", "content": correction},
                ]

        raise AgentCallError(
            f"{role}/{purpose}: {response_model.__name__} did not validate after "
            f"{attempt} provider round-trip(s) on {model} "
            f"({self.max_attempts} validation attempt(s), "
            f"{output_budget_expansions} output-budget expansion(s)).\n"
            + "\n".join(errors),
            failed_call_records=tuple(failed_call_records),
        )


# ---------------------------------------------------------------- helpers


# JSON-Schema keywords that structured-output implementations reject. Anthropic
# returns a 400 naming the offending keyword ("For 'number' type, properties
# maximum, minimum are not supported"); other providers behind OpenRouter vary,
# so the wire schema is trimmed to what the strictest of them accepts. This is
# what the official Anthropic SDKs do too — they strip unsupported constraints
# before sending and validate them client-side afterwards, which is exactly the
# split `agents/schemas.py` describes: the schema shapes the output, Pydantic
# enforces the bounds.
UNSUPPORTED_SCHEMA_KEYWORDS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "minItems",
        "maxItems",
        "uniqueItems",
    }
)

# Composition constructs the provider rejects outright. `anyOf`, `allOf`, `$ref`
# and `enum`/`const` are supported and load-bearing, so they stay.
#
# `discriminator` is an OpenAPI extension rather than JSON Schema, and Pydantic
# emits it beside the `oneOf` it generates for a discriminated union. Dropping it
# loses nothing: every branch already carries its tag as a `const`, which is
# where a decoder reads the discriminant from anyway.
#
# The rest never appear in our models today (verified across every response model
# in `agents/schemas.py` and `genesis.py`) and are listed defensively, so a future
# field that emits one degrades to a looser schema instead of a hard 400. Looser
# is safe here for the same reason stripped bounds are: Pydantic is the gate.
_STRIPPED_STRUCTURAL_KEYS = frozenset(
    {
        "discriminator",
        "not",
        "if",
        "then",
        "else",
        "dependentSchemas",
        "dependentRequired",
        "propertyNames",
        "contains",
        "prefixItems",
    }
)

# Where sub-schemas live, so the walk descends into schemas and never into data.
# `properties` is a *map* of caller-chosen names — a field legitimately named
# "pattern" or "maximum" must not be mistaken for the keyword of that name.
_SUBSCHEMA_KEYS = ("items", "additionalProperties")
_SUBSCHEMA_LIST_KEYS = ("anyOf", "allOf", "oneOf")
_SUBSCHEMA_MAP_KEYS = ("properties", "$defs", "definitions", "patternProperties")


def sanitize_json_schema(schema: Any) -> Any:
    """Rewrite a Pydantic schema into one the provider will accept.

    Three transformations, at every depth:

    * **Constraint keywords are stripped and restated in the description.**
      Dropping a bound silently would cost real accuracy: the model no longer
      knows that `discount_pct` tops out at 0.6, emits 0.8, fails Pydantic, and
      burns a retry. `description` *is* supported, so the bound survives as
      prose.
    * **`oneOf` becomes `anyOf`.** Pydantic emits `oneOf` for a discriminated
      union and the provider rejects the keyword by name. The rewrite is exact
      rather than approximate: every branch of a discriminated union pins its
      tag with a `const`, so at most one branch can ever match a given payload
      and "exactly one" and "at least one" accept precisely the same documents.
    * **Unsupported composition keywords are dropped**, leaving a looser schema
      that Pydantic still holds to the original contract.
    """
    if not isinstance(schema, dict):
        return schema

    kept: dict[str, Any] = {}
    removed: dict[str, Any] = {}
    for key, value in schema.items():
        if key in UNSUPPORTED_SCHEMA_KEYWORDS:
            removed[key] = value
        elif key in _STRIPPED_STRUCTURAL_KEYS:
            continue
        else:
            kept[key] = value

    for key in _SUBSCHEMA_KEYS:
        if isinstance(kept.get(key), dict):
            kept[key] = sanitize_json_schema(kept[key])
    for key in _SUBSCHEMA_LIST_KEYS:
        if isinstance(kept.get(key), list):
            kept[key] = [sanitize_json_schema(branch) for branch in kept[key]]
    for key in _SUBSCHEMA_MAP_KEYS:
        node = kept.get(key)
        if isinstance(node, dict):
            kept[key] = {name: sanitize_json_schema(sub) for name, sub in node.items()}

    # Fold `oneOf` into `anyOf` after recursing, so the branches are already
    # clean. A node carrying both is merged rather than having one silently win.
    one_of = kept.pop("oneOf", None)
    if isinstance(one_of, list):
        existing_any = kept.get("anyOf")
        kept["anyOf"] = (existing_any if isinstance(existing_any, list) else []) + one_of

    note = _describe_constraints(removed)
    if note:
        existing = str(kept.get("description", "")).strip()
        kept["description"] = f"{existing} {note}".strip() if existing else note
    return kept


def _describe_constraints(removed: dict[str, Any]) -> str:
    """Render stripped keywords as a parenthesised English clause."""
    if not removed:
        return ""

    parts: list[str] = []
    low, high = removed.get("minimum"), removed.get("maximum")
    if low is not None and high is not None:
        parts.append(f"between {_num(low)} and {_num(high)}")
    elif low is not None:
        parts.append(f"at least {_num(low)}")
    elif high is not None:
        parts.append(f"at most {_num(high)}")

    if "exclusiveMinimum" in removed:
        parts.append(f"greater than {_num(removed['exclusiveMinimum'])}")
    if "exclusiveMaximum" in removed:
        parts.append(f"less than {_num(removed['exclusiveMaximum'])}")
    if "multipleOf" in removed:
        parts.append(f"a multiple of {_num(removed['multipleOf'])}")

    min_len, max_len = removed.get("minLength"), removed.get("maxLength")
    if min_len is not None and max_len is not None:
        parts.append(f"{min_len} to {max_len} characters long")
    elif min_len is not None:
        parts.append(f"at least {min_len} characters long")
    elif max_len is not None:
        parts.append(f"at most {max_len} characters long")

    min_items, max_items = removed.get("minItems"), removed.get("maxItems")
    if min_items is not None and max_items is not None:
        parts.append(f"a list of {min_items} to {max_items} items")
    elif min_items is not None:
        parts.append(f"a list of at least {min_items} items")
    elif max_items is not None:
        parts.append(f"a list of at most {max_items} items")

    if "pattern" in removed:
        parts.append(f"matching the regular expression {removed['pattern']}")
    if removed.get("uniqueItems"):
        parts.append("free of duplicate items")

    return f"(must be {', '.join(parts)})" if parts else ""


def _num(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def json_schema_for(model: type[BaseModel]) -> dict[str, Any]:
    """The wire-safe JSON Schema for a decision model."""
    return sanitize_json_schema(model.model_json_schema())


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json_object(content: str) -> Any:
    """Pull the first complete JSON object out of a model response.

    Providers that ignore `response_format` wrap the object in a code fence or
    bracket it with prose, so a bare `json.loads` is not enough.
    """
    text = (content or "").strip()
    if not text:
        raise ValueError("the response was empty")

    for candidate in _candidates(text):
        try:
            return json.loads(candidate, parse_int=_bounded_json_int)
        except json.JSONDecodeError:
            continue
    raise ValueError("no parseable JSON object was found in the response")


def _bounded_json_int(value: str) -> int:
    digits = value.lstrip("-")
    if len(digits) > MAX_JSON_INTEGER_DIGITS:
        raise ValueError(
            f"integer literal has {len(digits)} digits; use a bounded numeric "
            f"value with at most {MAX_JSON_INTEGER_DIGITS} digits"
        )
    return int(value)


def _candidates(text: str) -> list[str]:
    out = [text]
    fenced = _FENCE.search(text)
    if fenced:
        out.append(fenced.group(1).strip())
    braced = _first_balanced_object(text)
    if braced:
        out.append(braced)
    return out


def _first_balanced_object(text: str) -> str | None:
    """The first `{...}` whose braces balance, ignoring braces inside strings."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _format_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        lines = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"]) or "<root>"
            lines.append(f"  {loc}: {err['msg']}")
        return f"{len(lines)} validation error(s):\n" + "\n".join(lines)
    return str(exc)


def _provider_response_detail(response: LLMResponse, max_tokens: int) -> str:
    """Compact provider evidence that survives a rolled-back agent day."""
    output = "unknown" if response.output_tokens is None else str(response.output_tokens)
    detail = [
        f"finish_reason={response.finish_reason or 'unknown'}",
        f"output_tokens={output}/{max_tokens}",
        f"content_chars={len(response.content)}",
    ]
    raw = response.raw
    if isinstance(raw, dict):
        provider_error = raw.get("error")
        if provider_error:
            detail.append(f"provider_error={str(provider_error)[:300]}")
        choices = raw.get("choices")
        if isinstance(choices, list):
            detail.append(f"choices={len(choices)}")
            if choices and isinstance(choices[0], dict):
                message = choices[0].get("message")
                if isinstance(message, dict):
                    fields = ",".join(sorted(message))
                    if fields:
                        detail.append(f"message_fields={fields}")
    return ", ".join(detail)


def _output_budget_exhausted(response: LLMResponse, max_tokens: int) -> bool:
    """Whether a malformed reply likely ran out of room before final JSON."""
    if (response.finish_reason or "").lower() in {
        "length",
        "max_tokens",
        "max_output_tokens",
    }:
        return True
    if (
        response.output_tokens is not None
        and max_tokens > 0
        and response.output_tokens >= int(max_tokens * 0.95)
    ):
        return True
    if (
        response.content.strip()
        or response.finish_reason
        or response.output_tokens is not None
    ):
        return False
    raw = response.raw
    if not isinstance(raw, dict) or raw.get("error"):
        return False
    choices = raw.get("choices")
    return isinstance(choices, list) and (
        not choices
        or (
            isinstance(choices[0], dict)
            and isinstance(choices[0].get("message"), dict)
            and any(
                key in choices[0]["message"]
                for key in ("reasoning", "reasoning_content")
            )
        )
    )


def _provider_response_error(response: LLMResponse) -> str | None:
    """Return an embedded provider error from an OpenRouter-compatible reply."""
    raw_error = response.raw.get("error") if isinstance(response.raw, dict) else None
    if raw_error is None:
        return None
    if isinstance(raw_error, dict):
        message = raw_error.get("message") or raw_error.get("error")
        code = raw_error.get("code")
        if message and code:
            return f"{message} (code {code})"
        return str(message or raw_error)
    return str(raw_error)


def _is_transient_provider_error(exc: Exception | str) -> bool:
    """Recognize provider throttling and temporary upstream failures."""
    text = repr(exc).lower()
    return any(
        marker in text
        for marker in (
            "429",
            "rate limit",
            "rate-limited",
            "temporarily rate-limited",
            "temporarily unavailable",
            "service unavailable",
            "bad gateway",
            "gateway timeout",
            "upstream timeout",
            "connection reset",
            "timed out",
        )
    )


# Provider complaints that mean "this schema is not usable for constrained
# decoding" rather than "your request was wrong".
_FORMAT_REJECTION_MARKERS = (
    "response_format",
    "json_schema",
    "compiled grammar",
    "grammar is too large",
    "simplify your tool schemas",
    "output_config.format",
    "schema type",
)


def _looks_like_unsupported_format(exc: Exception) -> bool:
    text = repr(exc).lower()
    return any(marker in text for marker in _FORMAT_REJECTION_MARKERS)


def _log_call(
    conn: duckdb.DuckDBPyConnection | None,
    call_id: str,
    sim_date: date,
    role: str,
    model: str,
    purpose: str,
    request_json: Any,
    response_json: Any,
    finish_reason: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    latency_ms: int,
    error: str | None,
) -> LLMCallRecord:
    record = LLMCallRecord(
        llm_call_id=call_id,
        sim_date=sim_date,
        agent_role=role,
        model=model,
        purpose=purpose,
        request_json=_dump(request_json),
        response_json=_dump(response_json),
        finish_reason=finish_reason,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=latency_ms,
        error=error,
        created_at=datetime.now(),
    )
    if conn is not None:
        persist_llm_call_records(conn, (record,))
    return record


def _llm_call_record_values(record: LLMCallRecord) -> tuple[Any, ...]:
    return (
        record.llm_call_id,
        record.sim_date,
        record.agent_role,
        record.model,
        record.purpose,
        record.request_json,
        record.response_json,
        record.finish_reason,
        record.input_tokens,
        record.output_tokens,
        record.latency_ms,
        record.error,
        record.created_at,
    )


def persist_llm_call_records(
    conn: duckdb.DuckDBPyConnection,
    records: Iterable[LLMCallRecord],
) -> None:
    """Persist carried call rows after rollback, accepting only exact replays."""
    for record in records:
        values = _llm_call_record_values(record)
        inserted = conn.execute(
            "INSERT INTO ground_truth.llm_calls "
            "(llm_call_id, sim_date, agent_role, model, purpose, request_json, "
            "response_json, finish_reason, input_tokens, output_tokens, latency_ms, "
            "error, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT DO NOTHING RETURNING llm_call_id",
            values,
        ).fetchone()
        if inserted is not None:
            continue
        existing = conn.execute(
            "SELECT llm_call_id, sim_date, agent_role, model, purpose, "
            "request_json::VARCHAR, response_json::VARCHAR, finish_reason, "
            "input_tokens, output_tokens, latency_ms, error, created_at "
            "FROM ground_truth.llm_calls WHERE llm_call_id = ?",
            [record.llm_call_id],
        ).fetchone()
        if existing != values:
            raise ValueError(
                "LLM call ID collision with different payload: "
                f"{record.llm_call_id}"
            )


def verify_model_slugs(settings: Settings) -> dict[str, bool]:
    """Check every configured slug against OpenRouter's live catalog.

    The catalog listing needs no auth. Network-dependent, so nothing in the
    simulation calls it — it is for the operator checking a config by hand.
    """
    import urllib.request

    url = settings.openrouter.base_url.rstrip("/") + "/models"
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310
        catalog = json.load(response)
    known = {entry["id"] for entry in catalog.get("data", [])}
    configured = {
        role: settings.models.for_role(role)
        for role in sorted(MODEL_ROLES)
    }
    return {role: slug in known for role, slug in configured.items()}


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, default=str)


def _verbose_markdown(value: Any, indent: int = 0) -> list[str]:
    """Render a decision payload as markdown bullets for the --verbose stream.

    Generic on purpose: payload shapes vary per decision model, and this is
    console sugar, so an unfamiliar shape must degrade to something readable
    rather than raise. A list item that is an object gets its first field
    inlined on the bullet — for most models that is the name-like field, which
    makes a list of placements or SKUs scan like a table of contents.
    """
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return [f"{pad}- (empty)"]
        lines: list[str] = []
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}- **{key}:**")
                lines.extend(_verbose_markdown(item, indent + 1))
            else:
                lines.append(f"{pad}- **{key}:** {_verbose_scalar(item, indent)}")
        return lines
    if isinstance(value, list):
        if not value:
            return [f"{pad}- (none)"]
        lines = []
        for item in value:
            if isinstance(item, dict) and item:
                (key, first), *rest = item.items()
                if isinstance(first, (dict, list)):
                    lines.append(f"{pad}- **{key}:**")
                    lines.extend(_verbose_markdown(first, indent + 1))
                else:
                    lines.append(f"{pad}- **{key}:** {_verbose_scalar(first, indent)}")
                if rest:
                    lines.extend(_verbose_markdown(dict(rest), indent + 1))
            elif isinstance(item, (dict, list)):
                lines.extend(_verbose_markdown(item, indent))
            else:
                lines.append(f"{pad}- {_verbose_scalar(item, indent)}")
        return lines
    return [f"{pad}{_verbose_scalar(value, indent)}"]


def _verbose_scalar(value: Any, indent: int = 0) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return f"{int(value):,}"
        return f"{value:,.2f}"
    if isinstance(value, int):
        return f"{value:,}"
    text = str(value)
    if "\n" in text:
        block = "  " * (indent + 1)
        return "\n" + "\n".join(f"{block}{line}" for line in text.splitlines())
    return text


__all__ = [
    "ROLES",
    "AgentCallError",
    "AgentRunner",
    "ChatBackend",
    "LLMCallRecord",
    "LLMResponse",
    "LineStopped",
    "RunnerCacheSnapshot",
    "StructuredCallResult",
    "UNSUPPORTED_SCHEMA_KEYWORDS",
    "OpenRouterBackend",
    "extract_json_object",
    "handle_agent_failure",
    "json_schema_for",
    "persist_llm_call_records",
    "sanitize_json_schema",
    "verify_model_slugs",
]
