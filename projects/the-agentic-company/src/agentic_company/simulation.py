"""The turn loop.

`sim.state.sim_date` is **the last day that has been simulated**, so a tick of N
days runs `sim_date + 1 .. sim_date + N`. Each day is one DuckDB transaction:
either the whole day lands or none of it does, which is what makes an
interrupted tick resumable without a repair step.

The LLM phases are hooks with no default behaviour, so a tick with none of them
supplied is pure physics and needs no API key.

    on_weekly_agents(conn, sim_date)   Mondays  — Supply Chain, Marketing,
                                                  Warehouse, Finance + DM turn
    on_monthly_sop(conn, sim_date)     first Monday of the month — S&OP
    on_quarterly(conn, sim_date)       quarter start — line reviews, board memo,
                                       end-state evaluation
    on_after_day(conn, sim_date)       after physics — rulings on materialized
                                       state such as launch reception

`agents.build_all_hooks` supplies all four. A hook that raises will abort and
roll back the whole day, so the agent layer catches its own failures internally
and degrades to the previous period's levers rather than propagating.

There is also an `on_before_day` hook, which runs *outside* the day's
transaction and sees the world as of the last completed day.
`checkpoints.build_before_day_hook` uses it to snapshot the database before a
day the agents will decide something, which is what makes `sim branch` possible.

A run that has reached an ending refuses to tick at all: `sim.state.phase` is
`ended` and `run_tick` raises `SimulationEnded` rather than quietly appending
days to a company that no longer exists.

Generator order within a day matters and is deliberate: capacity is created
before anything consumes it, receiving lands stock before demand can sell it,
and the ledger is only closed once every economic event has been posted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Protocol

import duckdb

from agentic_company.agents.base import persist_llm_call_records
from agentic_company.config import Settings
from agentic_company.engine import customers as customers_engine
from agentic_company.engine import (
    backoffice_capacity,
    crisis_actions,
    dtc,
    finance,
    financing,
    hr,
    inventory,
    orders_fulfillment,
    product_capacity,
    support,
    warehouse,
    wholesale,
)
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.engine.replay_state import (
    capture_before_day,
    has_complete_before_day_snapshot,
    restore_before_day,
)
from agentic_company.engine.sanity import Finding, run_sanity_suite
from agentic_company.engine.simtime import is_first_monday, is_monday, is_quarter_start
from agentic_company.erp import (
    account_prospects,
    catalog,
    commercial,
    crisis_actions as crisis_actions_erp,
    financing as financing_erp,
    headcount,
    line_review,
    order_to_cash_integrity,
    product_development,
    procure_to_pay_integrity,
    supplier_quote_integrity,
)
from agentic_company.erp.order_to_cash_accounting import flush_journal_links
from agentic_company.integrity import assert_world_consistent
from agentic_company.state import advance_state_date, append_run_log, read_state


class PhaseHook(Protocol):
    def __call__(self, conn: duckdb.DuckDBPyConnection, sim_date: date) -> None: ...


class SimulationEnded(RuntimeError):
    """Raised when a tick is attempted on a run that has already finished."""


class UnsafeReplay(RuntimeError):
    """Raised when replay would rewrite history underneath newer closed days."""


def _ended_message(state) -> str:
    endgame = state.company_profile.get("endgame") or {}
    ending = endgame.get("ending", "an ending")
    ended_on = endgame.get("ended_on", state.sim_date)
    reason = endgame.get("reason", "")
    return (
        f"This run ended on {ended_on} — {ending}."
        + (f" {reason.capitalize()}." if reason else "")
        + " There are no further days to simulate; the board minutes in "
        "comms.board_minutes are the last word. Start a new run with `sim reset`."
    )


@dataclass
class TickResult:
    days_run: int
    start_date: date | None
    end_date: date | None
    findings: list[Finding]
    warnings: list[str]

    @property
    def ok(self) -> bool:
        return not any(f.severity == "error" for f in self.findings)


def run_tick(
    conn: duckdb.DuckDBPyConnection,
    days: int = 1,
    *,
    settings: Settings | None = None,
    on_weekly_agents: PhaseHook | None = None,
    on_monthly_sop: PhaseHook | None = None,
    on_quarterly: PhaseHook | None = None,
    on_after_day: PhaseHook | None = None,
    run_sanity: bool = True,
    echo_sanity: bool = True,
    progress: Callable[[date, int, int], None] | None = None,
    on_before_day: PhaseHook | None = None,
) -> TickResult:
    state = read_state(conn)
    if state is None:
        raise RuntimeError("sim.state is empty — run `sim init` first.")
    if state.phase == "ended":
        raise SimulationEnded(_ended_message(state))

    first_day = state.sim_date + timedelta(days=1)
    _assert_replay_is_tail_only(conn, first_day)
    assert_world_consistent(conn)

    tick = TickContext.load(
        conn,
        state.seed,
        state.company_profile,
        settings=settings,
    )
    last_day: date | None = None
    requested_last_day = first_day + timedelta(days=max(0, days - 1))
    # A completed day always has a cash close, and the close and state advance
    # commit atomically. Prefetch replay dates once so ordinary forward days do
    # not execute dozens of no-op rewind/delete statements.
    replay_dates = (
        {
            row[0]
            for row in conn.execute(
                "SELECT sim_date FROM finance.cash_daily "
                "WHERE sim_date BETWEEN ? AND ?",
                [first_day, requested_last_day],
            ).fetchall()
        }
        if days > 0
        else set()
    )

    for offset in range(days):
        sim_date = first_day + timedelta(days=offset)
        if on_before_day is not None:
            # Outside the day's transaction on purpose: this is where
            # `checkpoints` snapshots the database, and ATTACH cannot run inside
            # a transaction. Anything here sees the world as of the last
            # completed day.
            on_before_day(conn, sim_date)
        conn.begin()
        try:
            _run_one_day(
                tick,
                sim_date,
                on_weekly_agents=on_weekly_agents,
                on_monthly_sop=on_monthly_sop,
                on_quarterly=on_quarterly,
                on_after_day=on_after_day,
                replay_existing=sim_date in replay_dates,
            )
            advance_state_date(conn, sim_date)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            # Provider attempts are logged inside the day's transaction so a
            # successful day commits them atomically with its decision. A
            # line-stopping call carries its exact failed rows through the
            # exception; restore only those diagnostics after rollback while
            # leaving every business write from the failed day erased.
            persist_llm_call_records(
                conn,
                getattr(exc, "failed_call_records", ()),
            )
            # Everything the day wrote is gone, including the run-log entry the
            # failing phase left behind. Re-write the diagnosis now that we are
            # outside the transaction, or the operator is left with a stopped
            # line and no record of why.
            append_run_log(
                conn, sim_date, "ERROR", "tick",
                "day failed and was rolled back",
                {"error": repr(exc), "detail": str(exc)},
            )
            raise
        last_day = sim_date
        if progress is not None:
            progress(sim_date, offset + 1, days)

    findings: list[Finding] = []
    if run_sanity and last_day is not None:
        findings = run_sanity_suite(conn, first_day, last_day, echo=echo_sanity)

    for warning in tick.warnings:
        append_run_log(conn, last_day, "WARN", "engine", warning)

    return TickResult(
        days_run=days,
        start_date=first_day if last_day else None,
        end_date=last_day,
        findings=findings,
        warnings=list(tick.warnings),
    )


def _run_one_day(
    tick: TickContext,
    sim_date: date,
    *,
    on_weekly_agents: PhaseHook | None,
    on_monthly_sop: PhaseHook | None,
    on_quarterly: PhaseHook | None,
    on_after_day: PhaseHook | None,
    replay_existing: bool,
) -> None:
    conn = tick.conn

    # Clear the day before anything writes to it, so a replay regenerates rather
    # than duplicates. This has to precede the LLM phases, not just the physics:
    # an agent files buy requisitions and headcount reqs dated today, and a purge
    # that ran afterwards would delete them the moment they were written.
    # Nothing below reads rows dated today, only earlier ones.
    if replay_existing:
        if not has_complete_before_day_snapshot(conn, sim_date):
            raise RuntimeError(
                f"cannot replay {sim_date}: "
                "exact pre-day parent snapshot is missing"
            )
        _purge_day(conn, sim_date)
        # TickContext deliberately caches the customer pool across a normal
        # forward run. A replay is different: O2C rewind just restored customer
        # aggregates, churn, and experience effects in DuckDB. Supplier-quote
        # rewind may also have removed materialized catalog state. Refresh both
        # projections before demand or inventory reads them.
        tick.refresh_customers()
        tick.refresh_skus()

    # Exact pre-day images make in-place parent updates replayable. This lands
    # inside the day transaction, so a failed day cannot leave a false restore
    # point behind.
    capture_before_day(conn, sim_date)

    # --- LLM phases (no-ops when the agent layer is off) ------------------
    # They run before the day's physics so that decisions taken this morning
    # are already in ground_truth.decisions when params are resolved.
    if is_quarter_start(sim_date) and on_quarterly is not None:
        on_quarterly(conn, sim_date)
    if is_first_monday(sim_date) and on_monthly_sop is not None:
        on_monthly_sop(conn, sim_date)
    if is_monday(sim_date) and on_weekly_agents is not None:
        on_weekly_agents(conn, sim_date)
    if is_monday(sim_date):
        # An agent may have introduced SKUs; pick them up before demand runs.
        tick.refresh_skus()

    # --- deterministic physics -------------------------------------------
    params = resolve_params(conn, sim_date, company_profile=tick.company_profile)
    ctx = build_day_context(tick, sim_date, params)
    ctx.defer_o2c_journal_links = True

    # Crisis commitments alter today's capacity and cash before operating plans
    # are calculated (for example, an approved RIF posts severance immediately).
    crisis_actions.run_day(ctx)

    # Before anything spends: a facility that matured overnight stops being
    # borrowing capacity, and the purchase-order cash gate has to see that.
    finance.expire_matured_facilities(ctx)

    warehouse.plan_day(ctx)
    backoffice_capacity.run_day(ctx)
    product_capacity.run_day(ctx)
    inventory.run_day(ctx)
    wholesale.run_day(ctx, allocations_are_current=True)
    dtc.run_day(ctx, allocations_are_current=True)
    orders_fulfillment.run_day(ctx)
    support.run_day(ctx)
    customers_engine.run_day(ctx)
    hr.run_day(ctx)
    # Negotiated cash — a funded loan, a rescue, tooling capex, a DM windfall —
    # lands before the bills are paid, so money agreed this morning is money the
    # company can actually spend today.
    financing.run_day(ctx)
    finance.run_day(ctx)
    warehouse.close_day(ctx)
    inventory.write_snapshot(ctx, allocations_are_current=True)
    finance.close_day(ctx)
    flush_journal_links(ctx)

    ctx.customers.flush(conn)
    if on_after_day is not None:
        # Post-physics agent work observes SKUs materialized today and remains
        # atomic with the business day. A failure halts and rolls back the day.
        on_after_day(conn, sim_date)
    # Daily writers only need the affected P2P graph at the commit boundary;
    # operator diagnostics retain the exhaustive full-history audit.
    procure_to_pay_integrity.assert_day_commit_consistent(conn, sim_date)
    commercial.assert_day_commit_consistent(conn, sim_date)
    crisis_actions_erp.assert_day_commit_consistent(conn, sim_date)
    financing_erp.assert_day_commit_consistent(conn, sim_date)
    headcount.assert_day_commit_consistent(conn, sim_date)
    catalog.assert_day_commit_consistent(conn, sim_date)
    product_development.assert_day_commit_consistent(conn, sim_date)
    supplier_quote_integrity.assert_day_commit_consistent(conn, sim_date)
    account_prospects.assert_day_commit_consistent(conn, sim_date)
    # Sole-owner O2C handlers validate their own state transitions as they
    # write. Reconcile the cross-handler derivations and batched accounting
    # once, after every document and journal is present but before commit.
    # Operator tools and explicit diagnostics retain the exhaustive audit.
    order_to_cash_integrity.assert_day_commit_consistent(conn, sim_date)
    finance.assert_cash_rollforward_consistent(conn, sim_date)


def _assert_replay_is_tail_only(
    conn: duckdb.DuckDBPyConnection,
    first_day: date,
) -> None:
    """Refuse to purge a closed day while newer closed days still exist.

    Each ordinary day commits its business rows and the state-date advance in
    one transaction, so a crash resume starts on an unwritten day. A completed
    day can be replayed only when it is the current tail (for deterministic
    verification). Replaying an older day in place would delete creation-day
    parents such as purchase orders while preserving their later receipts,
    payments, and shipments.
    """
    latest = conn.execute(
        "SELECT max(sim_date) FROM finance.cash_daily"
    ).fetchone()[0]
    if latest is None or first_day >= latest:
        return
    raise UnsafeReplay(
        f"cannot replay {first_day}: newer completed day {latest} exists; "
        "restore a checkpoint from before the replay boundary or start a new run"
    )


# Every table the daily engine writes, paired with the column that dates each
# row — or None where rows are not filed under a single day and only a full
# reset can clear them. One list, two consumers: `_purge_day` (replay of one
# day) and `reset_engine_output` (rewind the world). A new generator writing a
# new table belongs here and nowhere else.
ENGINE_OUTPUT_TABLES: tuple[tuple[str, str | None], ...] = (
    ("dtc.order_items", "sim_date"),
    ("dtc.orders", "sim_date"),
    ("dtc.returns", "sim_date"),
    ("dtc.customer_experience_effects", "sim_date"),
    ("dtc.web_sessions_daily", "sim_date"),
    ("dtc.customers", None),
    ("marketing.ad_spend_daily", "sim_date"),
    ("marketing.spend_planning_reviews", "sim_date"),
    ("marketing.email_sends", "sim_date"),
    ("cx.csat_responses", "sim_date"),
    ("cx.support_tickets", "sim_date"),
    ("ops.po_receipts", "sim_date"),
    ("ops.order_allocations", "sim_date"),
    ("ops.outbound_shipments", "sim_date"),
    ("ops.warehouse_shifts", "sim_date"),
    ("ops.supplier_risk_daily", "sim_date"),
    ("ops.inventory_snapshots", "sim_date"),
    ("ops.inbound_containers", "depart_date"),
    ("ops.purchase_orders", "sim_date"),
    ("ops.po_requests", "sim_date"),
    ("ops.supplier_quote_commitments", None),
    ("ops.product_development_queue", None),
    ("ops.supplier_qualifications", None),
    ("wholesale.wholesale_shipments", "sim_date"),
    ("wholesale.wholesale_order_items", "sim_date"),
    ("wholesale.wholesale_orders", "sim_date"),
    ("wholesale.chargebacks", "sim_date"),
    ("wholesale.retail_sellthrough_weekly", None),
    ("wholesale.commitment_changes", None),
    ("hr.payroll_runs", "sim_date"),
    ("hr.requisitions", "sim_date"),
    ("hr.headcount_reductions", None),
    ("hr.department_load_daily", "sim_date"),
    ("hr.headcount_monthly", None),
    ("finance.ar_invoices", "sim_date"),
    ("finance.customer_receipts", "sim_date"),
    ("finance.customer_credits", "sim_date"),
    ("finance.o2c_journal_links", "sim_date"),
    ("finance.ap_bills", "sim_date"),
    ("finance.ap_payments", "sim_date"),
    ("finance.payables_terms_agreements", None),
    ("finance.equity_events", None),
    # A prepayment authorization is filed under the day Finance made it, so
    # replaying that day clears it and the re-run writes it again under the same
    # deterministic id. Facility rows are deliberately not here: one created
    # weeks ago has to survive the replay of today.
    ("finance.debt_prepayments", "sim_date"),
    ("finance.gl_entries", "sim_date"),
    ("finance.pnl_daily", "sim_date"),
    ("finance.cash_daily", "sim_date"),
    ("finance.kpi_daily", "sim_date"),
    ("finance.otb_daily", "sim_date"),
    ("workflow.events", "sim_date"),
    ("ground_truth.params_daily", "sim_date"),
    ("sim.run_log", "sim_date"),
    ("sim.distress_state", None),
    ("sim.replay_state_snapshots", "snapshot_date"),
)


def _purge_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> bool:
    """Clear a single day and report whether cached customers were rewound."""
    _assert_replay_is_tail_only(conn, sim_date)
    rewinds_customer_projection = bool(
        conn.execute(
            "SELECT EXISTS (SELECT 1 FROM dtc.orders WHERE sim_date = ?) "
            "OR EXISTS (SELECT 1 FROM dtc.customer_experience_effects "
            "WHERE sim_date = ?)",
            [sim_date, sim_date],
        ).fetchone()[0]
    )
    procure_to_pay_integrity.rewind_day(conn, sim_date)
    hr.rewind_day(conn, sim_date)
    headcount.rewind_day(conn, sim_date)
    catalog.rewind_day(conn, sim_date)
    support.rewind_day(conn, sim_date)
    customers_engine.rewind_day(conn, sim_date)
    commercial.rewind_day(conn, sim_date)
    crisis_actions_erp.rewind_day(conn, sim_date)
    order_to_cash_integrity.rewind_day(conn, sim_date)
    line_review.rewind_day(conn, sim_date)
    account_prospects.rewind_day(conn, sim_date)
    # Specialized ERP reversals use today's lifecycle rows to unwind their
    # document graphs. Restore the exact parent image after those reversals and
    # before the dated rows (including the image itself) are deleted.
    restore_before_day(conn, sim_date)
    for table, column in ENGINE_OUTPUT_TABLES:
        if column is None:
            continue
        conn.execute(f"DELETE FROM {table} WHERE {column} = ?", [sim_date])
    # Launch receptions are post-physics LLM output. Remove the prior same-day
    # ruling before replay resolves params, then let the after-day hook recreate
    # exactly one reception after the SKU materializes again.
    conn.execute(
        "DELETE FROM ground_truth.dm_events "
        "WHERE sim_date = ? AND event_type = 'launch_reception'",
        [sim_date],
    )
    # Supplier-created master data can be deleted only after same-day purchase
    # requests, orders, and containers no longer masquerade as older business
    # references. Earlier authority events remain available to reconstruct the
    # prior pending state because only this day's lifecycle rows were removed.
    supplier_quote_integrity.rewind_day(conn, sim_date)
    return rewinds_customer_projection


def reset_engine_output(conn: duckdb.DuckDBPyConnection) -> int:
    """Delete everything the daily engine has ever generated.

    Rewinding `sim.state` without this leaves a world that is internally
    inconsistent — the clock says day one while the customer pool, receivables,
    and open POs all carry a previous run's history — and the replay collides
    with rows it cannot see to purge. Catalog, suppliers, retail accounts,
    placements, departments and debt facilities are *not* touched: those are the
    company definition, not simulation output.
    """
    commercial.rewind_all(conn)
    cleared = 0
    for table, _column in ENGINE_OUTPUT_TABLES:
        cleared += conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        conn.execute(f"DELETE FROM {table}")
    return cleared
