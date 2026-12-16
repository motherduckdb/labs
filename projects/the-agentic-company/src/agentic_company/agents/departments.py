"""Run department cadences and apply their typed decisions.

Validation is handled by :mod:`agents.base`; this module clamps quantities,
writes physical effects, and records decisions for parameter resolution.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Sequence, TypeVar

import duckdb
from pydantic import BaseModel

from agentic_company.agents import (
    calibration,
    comms,
    dashboards,
    personas,
    preflight,
    weekly_actions,
    weekly_exceptions,
)
from agentic_company.agents.base import (
    AgentCallError,
    AgentRunner,
    RunnerCacheSnapshot,
    StructuredCallResult,
    handle_agent_failure,
    persist_llm_call_records,
)
from agentic_company.agents.department_apply import (
    apply_or_stop as _apply_or_stop,
)
from agentic_company.agents.department_plans import (
    apply_product as _apply_product,
    apply_sales as _apply_sales,
    latest_payload as _latest_payload,
)
from agentic_company.agents.cadence_nudges import nudges as _nudges
from agentic_company.agents.ceo_actions import (
    apply_ceo_decision as _apply_ceo,
    approved as _approved,
    create_product_variant as _create_product_variant,
    open_headcount_reductions as _open_headcount_reductions,
    open_requisitions as _open_requisitions,
    record_backoffice_dispositions as _record_backoffice_dispositions,
)
from agentic_company.agents.department_replay import (
    discard_decision as _discard_decision,
    reset_roles as _reset_roles,
)
from agentic_company.agents.department_recording import (
    decision_id as _decision_id,
    record_decision as _record_decision,
)
from agentic_company.agents.schemas import (
    CEODecision,
    FinancePlan,
    FinancePolicyPlan,
    FinanceRulingPlan,
    LowRunwayCEODecision,
    MarketingPlan,
    ProductPlan,
    SalesPlan,
    SupplyPlan,
    WarehousePlan,
)
from agentic_company.config import Settings
from agentic_company.erp import audit, product_development
from agentic_company.engine.crisis_cadence import requires_liquidity_stance
from agentic_company.state import append_run_log

M = TypeVar("M", bound=BaseModel)

WEEKLY_ROLES = ("supply_chain", "marketing", "warehouse", "finance")
MONTHLY_ROLES = ("ceo", "sales", "product")

@dataclass
class AgentPhaseResult:
    sim_date: date
    ran: list[str]
    failed: list[str]

    @property
    def ok(self) -> bool:
        return not self.failed


@dataclass
class _Draft:
    """A typed role draft held until coordinated checks have completed."""

    role: str
    purpose: str
    response_model: type[BaseModel]
    decision: BaseModel | None
    decision_suffix: str | None = None
    write_memo: bool = True


@dataclass(frozen=True)
class _ParallelRoleRequest:
    role: str
    purpose: str
    sim_date: date
    response_model: type[BaseModel]
    system: str
    briefing: str
    decision_suffix: str | None
    write_memo: bool


@dataclass(frozen=True)
class _ParallelRoleOutcome:
    request: _ParallelRoleRequest
    result: StructuredCallResult[BaseModel] | None = None
    error: Exception | None = None


# ---------------------------------------------------------------- parallel draft calls


def _parallel_call(
    runner: AgentRunner,
    request: _ParallelRoleRequest,
    cache: RunnerCacheSnapshot,
) -> _ParallelRoleOutcome:
    """Execute one frozen request without touching the live DuckDB connection."""
    try:
        result = runner.call_structured_deferred(
            request.role,
            request.purpose,
            request.system,
            request.briefing,
            request.response_model,
            request.sim_date,
            cache,
        )
    except Exception as exc:
        return _ParallelRoleOutcome(request=request, error=exc)
    return _ParallelRoleOutcome(request=request, result=result)


def _run_parallel_roles(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    runner: AgentRunner,
    sim_date: date,
    nudges: Sequence[str],
    result: AgentPhaseResult,
    role_specs: Sequence[
        tuple[str, type[BaseModel], Callable[[duckdb.DuckDBPyConnection, date, BaseModel], None]]
    ],
    *,
    purpose: str,
    preflight_enabled: bool,
) -> list[tuple[_Draft, Callable[[duckdb.DuckDBPyConnection, date, BaseModel], None]]]:
    """Render, call, and record an independent draft wave.

    Briefings are rendered before dispatch, workers only use copied runner
    state, and all audit/decision writes happen below in stable role order.
    The returned drafts are still unapplied so the caller can run its existing
    coordinated preflight and applier sequence.
    """
    requests: list[
        tuple[
            _ParallelRoleRequest,
            Callable[[duckdb.DuckDBPyConnection, date, BaseModel], None],
        ]
    ] = []
    for role, response_model, applier in role_specs:
        try:
            briefing = dashboards.render_briefing(
                role, conn, sim_date, nudges, settings
            )
        except Exception as exc:
            handle_agent_failure(
                settings,
                conn,
                sim_date,
                role,
                "briefing",
                exc,
                degraded_note=(
                    "briefing could not be rendered; the role is skipped this period"
                ),
            )
            result.failed.append(role)
            continue
        requests.append(
            (
                _ParallelRoleRequest(
                    role=role,
                    purpose=purpose,
                    response_model=response_model,
                    system=personas.persona_for(role, settings),
                    briefing=briefing,
                    decision_suffix=None,
                    write_memo=True,
                    sim_date=sim_date,
                ),
                applier,
            )
        )

    if not requests:
        return []

    # Force construction of the shared backend before threads start. This
    # avoids two workers racing to lazily initialize the live client.
    _ = runner.backend
    cache = runner.prepare_parallel_cache(
        conn,
        [(request.role, request.response_model) for request, _applier in requests],
    )
    max_workers = min(settings.agents.max_parallel_calls, len(requests))
    with ThreadPoolExecutor(
        max_workers=max_workers,
        thread_name_prefix="agent-draft",
    ) as executor:
        futures = [
            executor.submit(_parallel_call, runner, request, cache)
            for request, _applier in requests
        ]
        outcomes = [future.result() for future in futures]

    failures: list[tuple[_ParallelRoleRequest, Exception]] = []
    failed_records = []
    for outcome in outcomes:
        if outcome.result is not None:
            runner.merge_parallel_cache(conn, outcome.result.cache)
            persist_llm_call_records(conn, outcome.result.call_records)
            continue
        assert outcome.error is not None
        records = tuple(getattr(outcome.error, "failed_call_records", ()))
        persist_llm_call_records(conn, records)
        failed_records.extend(records)
        failures.append((outcome.request, outcome.error))

    if failures and settings.agents.on_error == "halt":
        first_request, first_error = failures[0]
        cause = AgentCallError(
            str(first_error),
            failed_call_records=tuple(failed_records),
        )
        handle_agent_failure(
            settings,
            conn,
            sim_date,
            first_request.role,
            first_request.purpose,
            cause,
            degraded_note=(
                "agent call failed; falling back to the previous period's levers"
            ),
        )

    for request, error in failures:
        handle_agent_failure(
            settings,
            conn,
            sim_date,
            request.role,
            request.purpose,
            error,
            degraded_note=(
                "agent call failed; falling back to the previous period's levers"
            ),
        )
        result.failed.append(request.role)

    drafts: list[
        tuple[_Draft, Callable[[duckdb.DuckDBPyConnection, date, BaseModel], None]]
    ] = []
    for outcome, (_request, applier) in zip(outcomes, requests, strict=True):
        if outcome.result is None:
            continue
        request = outcome.request
        decision = _finalize_role(
            conn,
            settings,
            runner,
            request.role,
            request.purpose,
            request.response_model,
            sim_date,
            request.briefing,
            outcome.result.value,
            outcome.result.call_id,
            result,
            preflight_enabled=preflight_enabled,
            decision_suffix=request.decision_suffix,
            write_memo=request.write_memo,
        )
        if decision is not None:
            drafts.append(
                (
                    _Draft(
                        request.role,
                        request.purpose,
                        request.response_model,
                        decision,
                        decision_suffix=request.decision_suffix,
                        write_memo=request.write_memo,
                    ),
                    applier,
                )
            )
    return drafts


# ---------------------------------------------------------------- phases


def run_monthly_sop(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner | None = None,
    extra_nudges: Sequence[str] = (),
    preflight_enabled: bool = False,
) -> AgentPhaseResult:
    """S&OP: departments draft first, then the CEO arbitrates the current plan.

    Sales and Product are intentionally called before the CEO. Their typed
    drafts and public memos are therefore present in the CEO's same-day
    briefing, while the CEO still owns the final envelope and launch rulings.
    """
    runner = runner or AgentRunner(settings)
    _reset_roles(conn, sim_date, MONTHLY_ROLES)

    try:
        calibration.run_calibration(conn, settings, sim_date)
    except Exception as exc:
        # Calibration feeds the bias nudges, so a silent failure here quietly
        # un-designs the forecast bias the whole dataset is built around.
        handle_agent_failure(
            settings, conn, sim_date, "calibration", "monthly_calibration", exc,
            degraded_note="forecast calibration failed; the S&OP runs without nudges",
        )
    nudges = [*_nudges(conn, settings, sim_date), *extra_nudges]

    result = AgentPhaseResult(sim_date=sim_date, ran=[], failed=[])

    # Sales and Product produce current-month drafts first.  They remain
    # deliberately partial-information roles; only their sanitized memos and
    # typed plans become available to the CEO's later briefing.
    monthly_specs = (
        ("sales", SalesPlan, _apply_sales),
        ("product", ProductPlan, _apply_product),
    )
    if preflight_enabled and settings.agents.max_parallel_calls > 1:
        monthly_drafts = _run_parallel_roles(
            conn,
            settings,
            runner,
            sim_date,
            nudges,
            result,
            monthly_specs,
            purpose="monthly_sop",
            preflight_enabled=True,
        )
    else:
        monthly_drafts: list[
            tuple[
                _Draft,
                Callable[[duckdb.DuckDBPyConnection, date, BaseModel], None],
            ]
        ] = []
        for role, model, applier in monthly_specs:
            decision = _run_role(
                conn,
                settings,
                runner,
                role,
                "monthly_sop",
                model,
                sim_date,
                nudges,
                result,
                preflight_enabled=preflight_enabled,
            )
            if decision is not None:
                if preflight_enabled:
                    monthly_drafts.append(
                        (
                            _Draft(
                                role,
                                "monthly_sop",
                                model,
                                decision,
                            ),
                            applier,
                        )
                    )
                else:
                    _apply_or_stop(
                        sim_date,
                        role,
                        "monthly_sop_apply",
                        applier,
                        conn,
                        sim_date,
                        decision,
                    )

    if preflight_enabled and monthly_drafts:
        _run_coordinated_preflight(
            conn,
            settings,
            runner,
            sim_date,
            nudges,
            result,
            [draft for draft, _applier in monthly_drafts],
        )
        for draft, applier in monthly_drafts:
            if draft.decision is not None:
                _apply_or_stop(
                    sim_date,
                    draft.role,
                    f"{draft.purpose}_apply",
                    applier,
                    conn,
                    sim_date,
                    draft.decision,
                )

    ceo_model = (
        LowRunwayCEODecision
        if requires_liquidity_stance(conn, sim_date)
        else CEODecision
    )
    ceo = _run_role(
        conn,
        settings,
        runner,
        "ceo",
        "monthly_sop",
        ceo_model,
        sim_date,
        nudges,
        result,
        preflight_enabled=preflight_enabled,
    )
    if ceo is not None:
        _apply_or_stop(
            sim_date,
            "ceo",
            "monthly_sop_apply",
            _apply_ceo,
            conn,
            sim_date,
            ceo,
        )

    # Keep the historical result ordering as a stable public summary. The
    # calls themselves above intentionally run draft-first; callers that need
    # execution chronology can inspect decision timestamps/IDs.
    result.ran = [role for role in MONTHLY_ROLES if role in result.ran]
    return result


# Finance is the one role called twice in a weekly cadence, against two disjoint
# schemas, from one byte-identical persona and one byte-identical briefing. The
# briefing template renders both turns' sections every time, so without these
# blocks the only signal telling Finance which turn it is in is the shape of the
# response model it was handed. Each block names this turn's fields and hands the
# other turn's sections back to the turn that owns them.
_FINANCE_POLICY_TURN = """

---

## This turn — Finance policy pass (turn 1 of 2 this week)

Finance takes two separate turns each week and this is the first. This is the
**policy** turn: you set the standing envelopes and open the cash actions
*before* Supply Chain, Marketing, and Warehouse spend against them. Nothing they
do this week has happened yet.

**What you decide in this turn.** These are the only fields your response schema
has; anything else you write is prose that nothing executes.
- `inventory_otb` — the month's open-to-buy override, landed cost.
- `recovery_otb` — the stockout-recovery envelope on top of it.
- `loan_request` — open a new borrowing.
- `capital_raise_request` — open an equity raise. One policy pass may open one
  financing negotiation, not both: naming a loan and a raise together is
  rejected.
- `payables_terms_requests` — ask suppliers to change payment terms.
- `principal_prepayments` — voluntary paydowns on existing facilities.

**What belongs to your other turn.** The rulings pass runs later in this same
weekly cycle, after the operating roles have run and their exceptions actually
exist. Every approval and disposition is decided there, not here: purchase-order
approvals and denials, headcount requisitions and reductions, exposure
overrides, covenant dispositions, and exception dispositions.

The briefing above is the same document in both turns, so it renders sections
that ask you to rule — "Exceptions awaiting your ruling", "Headcount
requisitions awaiting your ruling", "Headcount reductions awaiting your ruling",
"Purchasing guardrails requiring Finance disposition", and the procurement
exposure table. **Sections asking you to approve, deny, or dispose are answered
in your other turn, not this one.** Read them here as evidence of what the
envelopes you are about to set will have to absorb.
"""

_FINANCE_RULINGS_TURN = """

---

## This turn — Finance rulings pass (turn 2 of 2 this week)

Finance takes two separate turns each week and this is the second. Your policy
turn already ran: the open-to-buy envelope, any financing request, payables-terms
asks, and prepayments are set for this week and cannot be reopened here. The
operating roles have since run and spent against them. This is the **rulings**
turn — you adjudicate what came back.

**What you decide in this turn.** These are the only fields your response schema
has.
- `approved_po_ids` / `denied_po_ids` — purchase orders escalated to you.
- `approved_req_ids` / `denied_req_ids` — headcount requisitions.
- `approved_reduction_ids` / `denied_reduction_ids` — headcount reductions.
- `exposure_overrides` — raise or hold a supplier or category exposure limit.
- `covenant_dispositions` — your answer on each covenant matter.
- `exception_dispositions` — your ruling on each open exception, by request id.
- `cash_notes` — free text for what the ids above cannot carry.

Rule by exact id. An id you do not name is not ruled on, and prose such as
"approve all" or a role title executes nothing.

**Denial evidence standard.** Before denying on demand grounds, read the
briefing's service state: stockouts and unshipped wholesale demand are demand
evidence, and a forecast-vs-shipment bias ratio measured across stockout weeks
is void — it measures your own denials. Every denial names which gate binds —
cash, exposure, or demand with valid evidence — and the yes-path that would
flip it (smaller qty, later timing, ocean not air) in `cash_notes`; you cannot
resize a request, and Supply Chain cannot buy below MOQ.

**What belonged to your other turn.** The briefing above is the same document in
both turns, so the open-to-buy block still renders with its override language,
as do the standing loan position, the debt block, and the payables sections.
`inventory_otb`, `recovery_otb`, `loan_request`, `capital_raise_request`,
`payables_terms_requests`, and `principal_prepayments` are **policy-turn** fields
and your schema has none of them. **Sections asking you to set an envelope, open
financing, or move terms are answered in your other turn, not this one.** Read
them here as the constraint your rulings have to fit inside; if an envelope is
wrong, say so in `cash_notes` and change it in next week's policy turn.
"""


def run_weekly_agents(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner | None = None,
    extra_nudges: Sequence[str] = (),
    split_finance: bool = False,
    preflight_enabled: bool = False,
    exception_turns: bool = False,
) -> AgentPhaseResult:
    """Weekly execution.

    The live hook opts into Finance policy → operating roles → Finance rulings,
    and into the Sales/Product exception turns; the default one-pass path remains
    for isolated callers and old checkpoints.
    """
    runner = runner or AgentRunner(settings)
    _reset_roles(conn, sim_date, WEEKLY_ROLES)
    nudges = [*_nudges(conn, settings, sim_date), *extra_nudges]

    result = AgentPhaseResult(sim_date=sim_date, ran=[], failed=[])

    if exception_turns:
        # Before the operating roles: a coverage ask Sales raises this morning
        # should reach Supply Chain's briefing today, not next Monday.
        _run_exception_turns(conn, settings, runner, sim_date, nudges, result)

    if split_finance:
        # Finance sets the standing envelopes before operating roles spend
        # against them. The ruling pass runs after the resulting exceptions
        # exist, so it can adjudicate the actual asks rather than guessing.
        policy = _run_role(
            conn,
            settings,
            runner,
            "finance",
            "weekly_finance_policy",
            FinancePolicyPlan,
            sim_date,
            nudges,
            result,
            preflight_enabled=preflight_enabled,
            decision_suffix="policy",
            write_memo=False,
            briefing_renderer=lambda: dashboards.render_briefing(
                "finance", conn, sim_date, nudges, settings
            ).rstrip()
            + _FINANCE_POLICY_TURN,
        )
        if policy is not None:
            _apply_or_stop(
                sim_date,
                "finance",
                "weekly_finance_policy_apply",
                weekly_actions.apply_finance_policy,
                conn,
                sim_date,
                policy,
                settings=settings,
                decision_id=_decision_id(sim_date, "finance", "policy"),
            )

    role_specs = (
        # Supply Chain needs the purchasing thresholds to route its own buys, so
        # it is the one applier that takes settings.
        (
            "supply_chain",
            SupplyPlan,
            lambda c, d, p: weekly_actions.apply_supply(c, settings, d, p),
        ),
        ("marketing", MarketingPlan, weekly_actions.apply_marketing),
        ("warehouse", WarehousePlan, weekly_actions.apply_warehouse),
    )
    if not split_finance:
        role_specs = (
            *role_specs,
            (
                "finance",
                FinancePlan,
                lambda c, d, p: weekly_actions.apply_finance(
                    c, d, p, settings=settings
                ),
            ),
        )

    operating_drafts: list[
        tuple[_Draft, Callable[[duckdb.DuckDBPyConnection, date, BaseModel], None]]
    ] = []
    if split_finance and preflight_enabled and settings.agents.max_parallel_calls > 1:
        operating_drafts = _run_parallel_roles(
            conn,
            settings,
            runner,
            sim_date,
            nudges,
            result,
            role_specs,
            purpose="weekly",
            preflight_enabled=True,
        )
    else:
        for role, model, applier in role_specs:
            decision = _run_role(
                conn,
                settings,
                runner,
                role,
                "weekly",
                model,
                sim_date,
                nudges,
                result,
                preflight_enabled=preflight_enabled,
            )
            if decision is not None:
                if preflight_enabled and split_finance:
                    operating_drafts.append(
                        (
                            _Draft(role, "weekly", model, decision),
                            applier,
                        )
                    )
                else:
                    _apply_or_stop(
                        sim_date,
                        role,
                        "weekly_apply",
                        applier,
                        conn,
                        sim_date,
                        decision,
                    )

    if preflight_enabled and split_finance and operating_drafts:
        sales_context = _stored_plan(
            conn, "sales_plan", "sales", SalesPlan, sim_date
        )
        _run_coordinated_preflight(
            conn,
            settings,
            runner,
            sim_date,
            nudges,
            result,
            [draft for draft, _applier in operating_drafts],
            context_plans={"sales": sales_context} if sales_context else None,
        )
        for draft, applier in operating_drafts:
            if draft.decision is not None:
                _apply_or_stop(
                    sim_date,
                    draft.role,
                    f"{draft.purpose}_apply",
                    applier,
                    conn,
                    sim_date,
                    draft.decision,
                )

    if split_finance:
        ruling = _run_role(
            conn,
            settings,
            runner,
            "finance",
            "weekly_finance_rulings",
            FinanceRulingPlan,
            sim_date,
            nudges,
            result,
            preflight_enabled=preflight_enabled,
            decision_suffix="rulings",
            briefing_renderer=lambda: dashboards.render_briefing(
                "finance", conn, sim_date, nudges, settings
            ).rstrip()
            + _FINANCE_RULINGS_TURN,
        )
        if ruling is not None:
            _apply_or_stop(
                sim_date,
                "finance",
                "weekly_finance_rulings_apply",
                weekly_actions.apply_finance_rulings,
                conn,
                sim_date,
                ruling,
                decision_id=_decision_id(sim_date, "finance", "rulings"),
            )

    result.ran = [
        role
        for role in (*WEEKLY_ROLES, *weekly_exceptions.WEEKLY_EXCEPTION_ROLES)
        if role in result.ran
    ]

    return result


def _run_exception_turns(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    runner: AgentRunner,
    sim_date: date,
    nudges: Sequence[str],
    result: AgentPhaseResult,
) -> None:
    """Give Sales and Product a weekly turn only when one is owed.

    The gate is deterministic and runs before anything is rendered, so a week
    with nothing waiting costs no briefing and no model call — which is the whole
    point of leaving these two on a monthly strategy cadence.

    Preflight is deliberately not run here. It checks a monthly plan's envelopes
    and forecasts against authoritative state; a three-field exception
    disposition has no such surface, and buying a repair round trip for it would
    cost more than the turn.
    """
    weekly_exceptions.reset_weekly_exceptions(conn, sim_date)
    for role in weekly_exceptions.WEEKLY_EXCEPTION_ROLES:
        if not weekly_exceptions.has_weekly_business(role, conn, sim_date):
            continue
        model = weekly_exceptions.WEEKLY_MODELS[role]
        decision = _run_role(
            conn,
            settings,
            runner,
            role,
            "weekly_exception",
            model,
            sim_date,
            nudges,
            result,
            decision_suffix=weekly_exceptions.WEEKLY_SUFFIX,
            # One memo id exists per role per day, and on a first Monday the
            # monthly memo already owns it. The exception turn's effects are
            # typed and audited; it does not also get to overwrite the month's
            # public memo with a note about one prospect.
            write_memo=False,
            briefing_renderer=lambda role=role: (
                weekly_exceptions.render_weekly_briefing(
                    role, conn, sim_date, nudges
                )
            ),
        )
        if decision is None:
            continue
        _apply_or_stop(
            sim_date,
            role,
            "weekly_exception_apply",
            weekly_exceptions.APPLIERS[role],
            conn,
            sim_date,
            decision,
        )


# ---------------------------------------------------------------- one agent turn


def _finalize_role(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    runner: AgentRunner,
    role: str,
    purpose: str,
    response_model: type[M],
    sim_date: date,
    briefing: str,
    decision: M,
    call_id: str,
    result: AgentPhaseResult,
    *,
    preflight_enabled: bool = False,
    decision_suffix: str | None = None,
    write_memo: bool = True,
) -> M | None:
    """Run the serial post-call checks and record one accepted decision."""
    if preflight_enabled:
        decision_id = _decision_id(sim_date, role, decision_suffix)
        check = preflight.preflight_plan(conn, settings, sim_date, role, decision)
        preflight.record_preflight(conn, check, decision_id=decision_id)
        if check.has_material:
            draft_payload = json.dumps(
                decision.model_dump(mode="json"),
                default=str,
            )
            repair_prompt = (
                f"{briefing}\n\n## Current typed draft\n"
                f"{draft_payload}\n\n"
                "## Deterministic preflight findings\n"
                "The typed draft above conflicts with authoritative state. Make "
                "one bounded repair and return a complete replacement object. "
                "Do not claim an action unless its typed field contains it.\n"
                f"{json.dumps(check.as_dict(), default=str)}"
            )
            try:
                decision, call_id = runner.call_structured_logged(
                    role,
                    f"{purpose}_preflight_repair",
                    personas.persona_for(role, settings),
                    repair_prompt,
                    response_model,
                    sim_date,
                    conn,
                )
            except Exception as exc:
                handle_agent_failure(
                    settings,
                    conn,
                    sim_date,
                    role,
                    f"{purpose}_preflight_repair",
                    exc,
                    degraded_note=(
                        "preflight repair call failed; falling back to the previous "
                        "period's levers"
                    ),
                )
                result.failed.append(role)
                return None
            repaired = preflight.preflight_plan(
                conn,
                settings,
                sim_date,
                role,
                decision,
            )
            repaired = preflight.PreflightResult(
                repaired.sim_date,
                repaired.role,
                repaired.diagnostics,
                repair_attempted=True,
            )
            preflight.record_preflight(conn, repaired, decision_id=decision_id)
            if repaired.has_material:
                try:
                    raise preflight.PreflightRepairError(repaired)
                except Exception as exc:
                    handle_agent_failure(
                        settings,
                        conn,
                        sim_date,
                        role,
                        f"{purpose}_preflight",
                        exc,
                        degraded_note=(
                            "typed draft remained contradictory after one repair; "
                            "falling back to the previous period's levers"
                        ),
                    )
                    result.failed.append(role)
                    return None

    _record_decision(
        conn,
        sim_date,
        role,
        decision,
        call_id,
        decision_suffix=decision_suffix,
        write_memo=write_memo,
    )
    result.ran.append(role)
    return decision


def _run_role(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    runner: AgentRunner,
    role: str,
    purpose: str,
    response_model: type[M],
    sim_date: date,
    nudges: Sequence[str],
    result: AgentPhaseResult,
    *,
    preflight_enabled: bool = False,
    decision_suffix: str | None = None,
    write_memo: bool = True,
    briefing_renderer: Callable[[], str] | None = None,
) -> M | None:
    """Brief, call, record.

    Under the `halt` error policy a failure here raises `LineStopped` and takes
    the whole day down with it. Under `degrade` it returns None, and the role
    simply keeps last period's levers — which is what `resolve_params` does when
    no newer decision exists.
    """
    try:
        briefing = (
            briefing_renderer()
            if briefing_renderer is not None
            else dashboards.render_briefing(
                role, conn, sim_date, nudges, settings
            )
        )
    except Exception as exc:
        handle_agent_failure(
            settings, conn, sim_date, role, "briefing", exc,
            degraded_note="briefing could not be rendered; the role is skipped this period",
        )
        result.failed.append(role)
        return None

    try:
        decision, call_id = runner.call_structured_logged(
            role,
            purpose,
            personas.persona_for(role, settings),
            briefing,
            response_model,
            sim_date,
            conn,
        )
    except Exception as exc:
        handle_agent_failure(
            settings, conn, sim_date, role, purpose, exc,
            degraded_note="agent call failed; falling back to the previous period's levers",
        )
        result.failed.append(role)
        return None

    return _finalize_role(
        conn,
        settings,
        runner,
        role,
        purpose,
        response_model,
        sim_date,
        briefing,
        decision,
        call_id,
        result,
        preflight_enabled=preflight_enabled,
        decision_suffix=decision_suffix,
        write_memo=write_memo,
    )


def _run_coordinated_preflight(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    runner: AgentRunner,
    sim_date: date,
    nudges: Sequence[str],
    result: AgentPhaseResult,
    drafts: list[_Draft],
    *,
    context_plans: dict[str, BaseModel] | None = None,
) -> None:
    """Check a draft set before any of its deferred appliers mutate state."""
    plans = {
        draft.role: draft.decision
        for draft in drafts
        if draft.decision is not None
    }
    if not plans:
        return
    check = preflight.preflight_plans(
        conn,
        settings,
        sim_date,
        plans,
        context_plans=context_plans,
    )
    preflight.record_preflight(conn, check)
    if not check.has_material:
        return
    by_role = {draft.role: draft for draft in drafts}
    for role in sorted({item.role for item in check.material}):
        draft = by_role.get(role)
        if draft is None or draft.decision is None:
            # A material diagnostic owned by a context-only plan cannot be
            # repaired by the current draft set. Keep the evidence visible and
            # leave the current plans untouched; the owner will get its own
            # repair turn in the cadence that authored it.
            continue
        try:
            briefing = dashboards.render_briefing(
                role, conn, sim_date, nudges, settings
            )
            draft_payload = json.dumps(
                draft.decision.model_dump(mode="json"),
                default=str,
            )
            repair_prompt = (
                f"{briefing}\n\n## Current typed draft\n"
                f"{draft_payload}\n\n"
                "## Coordinated preflight findings\n"
                "The typed draft above conflicts with another current plan. "
                "Make one bounded repair to your owned fields and return a "
                "complete replacement object.\n"
                f"{json.dumps(check.as_dict(), default=str)}"
            )
            repaired, call_id = runner.call_structured_logged(
                role,
                f"{draft.purpose}_coordinated_preflight_repair",
                personas.persona_for(role, settings),
                repair_prompt,
                draft.response_model,
                sim_date,
                conn,
            )
            repaired_check = preflight.preflight_plan(
                conn, settings, sim_date, role, repaired
            )
            repaired_check = preflight.PreflightResult(
                repaired_check.sim_date,
                repaired_check.role,
                repaired_check.diagnostics,
                repair_attempted=True,
            )
            preflight.record_preflight(
                conn,
                repaired_check,
                decision_id=_decision_id(
                    sim_date, role, draft.decision_suffix
                ),
            )
            if repaired_check.has_material:
                raise preflight.PreflightRepairError(repaired_check)
            draft.decision = repaired
            _record_decision(
                conn,
                sim_date,
                role,
                repaired,
                call_id,
                decision_suffix=draft.decision_suffix,
                write_memo=draft.write_memo,
            )
        except Exception as exc:
            handle_agent_failure(
                settings,
                conn,
                sim_date,
                role,
                f"{draft.purpose}_coordinated_preflight_repair",
                exc,
                degraded_note=(
                    "coordinated preflight repair failed; the role's plan "
                    "was not applied this period"
                ),
            )
            _discard_decision(
                conn,
                sim_date,
                role,
                draft.decision_suffix,
            )
            draft.decision = None
            if role in result.ran:
                result.ran.remove(role)
            result.failed.append(role)

    final_plans = {
        draft.role: draft.decision
        for draft in drafts
        if draft.decision is not None
    }
    if not final_plans:
        return
    final = preflight.preflight_plans(
        conn,
        settings,
        sim_date,
        final_plans,
        context_plans=context_plans,
    )
    preflight.record_preflight(conn, final)
    for item in final.material:
        draft = by_role.get(item.role)
        if draft is None or draft.decision is None:
            continue
        _discard_decision(
            conn,
            sim_date,
            item.role,
            draft.decision_suffix,
        )
        draft.decision = None
        if item.role in result.ran:
            result.ran.remove(item.role)
        if item.role not in result.failed:
            result.failed.append(item.role)


def _stored_plan(
    conn: duckdb.DuckDBPyConnection,
    decision_type: str,
    agent_role: str,
    model: type[M],
    sim_date: date,
) -> M | None:
    """Load one exact-date typed decision for coordinated context checks."""
    row = conn.execute(
        "SELECT payload, rationale, memo_summary "
        "FROM ground_truth.decisions "
        "WHERE decision_type = ? AND agent_role = ? AND sim_date = ? "
        "ORDER BY decision_id DESC LIMIT 1",
        [decision_type, agent_role, sim_date],
    ).fetchone()
    if row is None:
        return None
    payload = row[0]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if not isinstance(payload, dict):
        return None
    payload = {
        **payload,
        "rationale": str(row[1] or ""),
        "memo_summary": str(row[2] or ""),
    }
    try:
        return model.model_validate(payload)
    except Exception:
        return None

__all__ = [
    "MONTHLY_ROLES",
    "WEEKLY_ROLES",
    "AgentPhaseResult",
    "run_monthly_sop",
    "run_weekly_agents",
]
