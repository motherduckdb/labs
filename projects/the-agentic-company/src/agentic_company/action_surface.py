"""Live-run acceptance gate for material exception/action/feedback chains.

The ERP tables remain authoritative. This module composes read-only detection,
tracking, and reporting helpers; running the gate cannot change a timeline.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import duckdb

from agentic_company.action_surface_models import (
    MONTHLY_ROLES,
    WEEKLY_ROLES,
    Attempt,
    ExceptionChain,
    GateResult,
    MemoMismatch,
    Observation,
    _one,
    _rows,
    classify_resumable_line_stop,
)
from agentic_company.action_surface_observations import detect_observations
from agentic_company.action_surface_reporting import write_artifacts
from agentic_company.action_surface_tracking import (
    _build_chains,
    _mark_observation_visibility,
    extract_attempts,
    find_memo_mismatches,
)
from agentic_company.engine.simtime import is_first_monday, is_monday, is_quarter_start

_EXPECTED_DECISION_TYPES = {
    "supply_chain": ("supply_plan",),
    "marketing": ("marketing_plan",),
    "warehouse": ("warehouse_plan",),
    # Either Finance pass counts as Finance having decided that Monday.
    "finance": ("finance_plan", "finance_policy_plan"),
    "ceo": ("ceo_decision",),
    "sales": ("sales_plan",),
    "product": ("product_plan",),
}


def _phase_findings(
    conn: duckdb.DuckDBPyConnection, start_date: date, end_date: date
) -> tuple[dict[str, int], list[str]]:
    expected_weekly_dates = [
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
        if is_monday(start_date + timedelta(days=offset))
    ]
    expected_monthly_dates = [
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
        if is_first_monday(start_date + timedelta(days=offset))
    ]
    expected_quarterly_dates = [
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
        if is_quarter_start(start_date + timedelta(days=offset))
    ]
    decision_rows = conn.execute(
        """
        SELECT d.sim_date, d.agent_role, d.decision_type, d.llm_call_id,
               c.sim_date, c.agent_role, c.error, c.response_json
        FROM ground_truth.decisions d
        LEFT JOIN ground_truth.llm_calls c
          ON c.llm_call_id = d.llm_call_id
        WHERE d.sim_date BETWEEN ? AND ?
        """,
        [start_date, end_date],
    ).fetchall()
    roles_by_date: dict[date, set[str]] = {}
    for (
        sim_date,
        role,
        decision_type,
        llm_call_id,
        call_sim_date,
        call_role,
        call_error,
        response_json,
    ) in decision_rows:
        normalized_role = str(role)
        if (
            str(decision_type)
            in _EXPECTED_DECISION_TYPES.get(normalized_role, ())
            and llm_call_id is not None
            and call_sim_date == sim_date
            and str(call_role) == normalized_role
            and call_error is None
            and response_json is not None
        ):
            roles_by_date.setdefault(sim_date, set()).add(normalized_role)
    dm_calls = {
        (row[0], str(row[1]))
        for row in conn.execute(
            """
            SELECT sim_date, purpose
            FROM ground_truth.llm_calls
            WHERE sim_date BETWEEN ? AND ?
              AND agent_role = 'dm'
              AND purpose IN ('weekly_turn', 'market_brief')
              AND error IS NULL
            """,
            [start_date, end_date],
        ).fetchall()
    }
    dm_market_brief_dates = {
        row[0]
        for row in conn.execute(
            """
            SELECT sim_date FROM ground_truth.dm_market_briefs
            WHERE sim_date BETWEEN ? AND ? AND llm_call_id IS NOT NULL
            """,
            [start_date, end_date],
        ).fetchall()
    }

    complete_weekly = [
        sim_date
        for sim_date in expected_weekly_dates
        if WEEKLY_ROLES <= roles_by_date.get(sim_date, set())
        and (sim_date, "weekly_turn") in dm_calls
    ]
    complete_monthly = [
        sim_date
        for sim_date in expected_monthly_dates
        if MONTHLY_ROLES <= roles_by_date.get(sim_date, set())
        and (sim_date, "market_brief") in dm_calls
        and sim_date in dm_market_brief_dates
    ]
    active_accounts_by_date = {
        sim_date: int(
            conn.execute(
                "SELECT count(*) FROM wholesale.retail_accounts "
                "WHERE coalesce(status, 'active') = 'active' "
                "AND coalesce(relationship_start_date, DATE '1900-01-01') "
                "<= ?",
                [sim_date],
            ).fetchone()[0]
        )
        for sim_date in expected_quarterly_dates
    }
    review_counts = dict(
        conn.execute(
            """
            SELECT sim_date, count(DISTINCT account_id)
            FROM wholesale.line_reviews
            WHERE sim_date BETWEEN ? AND ?
            GROUP BY sim_date
            """,
            [start_date, end_date],
        ).fetchall()
    )
    board_dates = {
        row[0]
        for row in conn.execute(
            """
            SELECT DISTINCT sim_date FROM comms.board_minutes
            WHERE sim_date BETWEEN ? AND ?
            """,
            [start_date, end_date],
        ).fetchall()
    }
    complete_quarterly = [
        sim_date
        for sim_date in expected_quarterly_dates
        if sim_date in board_dates
        and int(review_counts.get(sim_date, 0))
        == active_accounts_by_date[sim_date]
    ]
    counts = {
        "weekly_expected": len(expected_weekly_dates),
        "weekly_executed": len(complete_weekly),
        "dm_weekly_expected": len(expected_weekly_dates),
        "dm_weekly_executed": sum(
            (sim_date, "weekly_turn") in dm_calls
            for sim_date in expected_weekly_dates
        ),
        "monthly_expected": len(expected_monthly_dates),
        "monthly_executed": len(complete_monthly),
        "dm_monthly_expected": len(expected_monthly_dates),
        "dm_monthly_executed": sum(
            (sim_date, "market_brief") in dm_calls
            and sim_date in dm_market_brief_dates
            for sim_date in expected_monthly_dates
        ),
        "quarterly_expected": len(expected_quarterly_dates),
        "quarterly_executed": len(complete_quarterly),
    }
    findings: list[str] = []
    for sim_date in expected_weekly_dates:
        missing = sorted(WEEKLY_ROLES - roles_by_date.get(sim_date, set()))
        if missing:
            findings.append(
                f"weekly phase {sim_date}: missing roles {', '.join(missing)}"
            )
        if (sim_date, "weekly_turn") not in dm_calls:
            findings.append(f"weekly phase {sim_date}: missing DM weekly turn")
    for sim_date in expected_monthly_dates:
        missing = sorted(MONTHLY_ROLES - roles_by_date.get(sim_date, set()))
        if missing:
            findings.append(
                f"monthly S&OP phase {sim_date}: missing roles "
                f"{', '.join(missing)}"
            )
        if (sim_date, "market_brief") not in dm_calls:
            findings.append(f"monthly S&OP phase {sim_date}: missing DM market brief")
        elif sim_date not in dm_market_brief_dates:
            findings.append(
                f"monthly S&OP phase {sim_date}: DM market brief was not persisted"
            )
    for sim_date in expected_quarterly_dates:
        reviews = int(review_counts.get(sim_date, 0))
        active_accounts = active_accounts_by_date[sim_date]
        if sim_date not in board_dates or reviews != active_accounts:
            findings.append(
                f"quarterly phase {sim_date}: board minute="
                f"{sim_date in board_dates}, line reviews={reviews}/"
                f"{active_accounts}"
            )
    return counts, findings


def _integrity_findings(
    conn: duckdb.DuckDBPyConnection, start_date: date, end_date: date
) -> list[str]:
    findings: list[str] = []
    for row in _rows(
        conn,
        """
        SELECT sim_date, level, component, message, detail FROM sim.run_log
        WHERE sim_date BETWEEN ? AND ? AND level IN ('ERROR', 'WARN')
          AND component LIKE 'sanity%'
        ORDER BY sim_date, ts
        """,
        [start_date, end_date],
    ):
        findings.append(
            f"{row['sim_date']} {row['component']}: {row['message']} {row['detail'] or ''}".strip()
        )
    return findings


def _model_stats(
    conn: duckdb.DuckDBPyConnection, start_date: date, end_date: date
) -> dict[str, Any]:
    aggregate = _one(
        conn,
        """
        SELECT count(*)::BIGINT AS calls,
               count(*) FILTER (WHERE error IS NOT NULL)::BIGINT AS validation_or_provider_retries,
               coalesce(sum(input_tokens), 0)::BIGINT AS input_tokens,
               coalesce(sum(output_tokens), 0)::BIGINT AS output_tokens,
               coalesce(sum(latency_ms), 0)::BIGINT AS latency_ms
        FROM ground_truth.llm_calls WHERE sim_date BETWEEN ? AND ?
        """,
        [start_date, end_date],
    )
    aggregate["by_role"] = _rows(
        conn,
        """
        SELECT agent_role AS role, model,
               coalesce(
                   json_extract_string(request_json, '$.reasoning_effort'),
                   'unspecified'
               ) AS reasoning_effort,
               count(*)::BIGINT AS calls,
               count(*) FILTER (WHERE error IS NOT NULL)::BIGINT
                   AS failed_round_trips
        FROM ground_truth.llm_calls
        WHERE sim_date BETWEEN ? AND ?
        GROUP BY agent_role, model, reasoning_effort
        ORDER BY agent_role, model, reasoning_effort
        """,
        [start_date, end_date],
    )
    return aggregate


def _final_state(
    conn: duckdb.DuckDBPyConnection, end_date: date
) -> dict[str, Any]:
    state = _one(
        conn,
        "SELECT sim_date, phase, run_id, branch_name FROM sim.state WHERE id = 1",
    )
    pnl = _one(
        conn,
        """
        SELECT coalesce(sum(net_revenue), 0)::DOUBLE AS net_revenue,
               coalesce(sum(gross_profit), 0)::DOUBLE AS gross_profit,
               coalesce(sum(ebitda), 0)::DOUBLE AS ebitda,
               coalesce(sum(net_income), 0)::DOUBLE AS net_income
        FROM finance.pnl_daily WHERE sim_date <= ?
          AND sim_date > ? - INTERVAL 35 DAY
        """,
        [end_date, end_date],
    )
    cash = _one(
        conn,
        """
        SELECT closing_cash::DOUBLE AS closing_cash,
               credit_line_drawn::DOUBLE AS credit_line_drawn,
               credit_line_limit::DOUBLE AS credit_line_limit,
               available_liquidity::DOUBLE AS available_liquidity
        FROM finance.cash_daily WHERE sim_date <= ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [end_date],
    )
    inventory = _one(
        conn,
        """
        SELECT count(*) FILTER (WHERE is_stocked_out)::BIGINT AS stockout_skus,
               count(*) FILTER (WHERE is_dead_stock)::BIGINT AS dead_skus,
               coalesce(sum(inventory_value), 0)::DOUBLE AS inventory_value,
               coalesce(sum(inventory_value) FILTER (WHERE is_dead_stock), 0)::DOUBLE AS dead_value
        FROM ops.inventory_snapshots
        WHERE sim_date = (SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date <= ?)
        """,
        [end_date],
    )
    ap = _one(
        conn,
        """
        SELECT count(*) FILTER (
                   WHERE coalesce(amount, 0) > coalesce(amount_paid, 0)
               )::BIGINT AS open_bills,
               coalesce(sum(
                   greatest(coalesce(amount, 0) - coalesce(amount_paid, 0), 0)
               ), 0)::DOUBLE AS open_amount,
               count(*) FILTER (
                   WHERE due_date < ?
                     AND coalesce(amount, 0) > coalesce(amount_paid, 0)
               )::BIGINT AS overdue_bills,
               coalesce(sum(
                   CASE WHEN due_date < ?
                       THEN greatest(
                           coalesce(amount, 0) - coalesce(amount_paid, 0), 0
                       )
                       ELSE 0
                   END
               ), 0)::DOUBLE AS overdue_amount
        FROM finance.ap_bills
        """,
        [end_date, end_date],
    )
    debt = _one(
        conn,
        """
        SELECT count(*) FILTER (
                   WHERE coalesce(status, 'active') = 'active'
               )::BIGINT AS active_facilities,
               coalesce(sum(
                   CASE WHEN coalesce(status, 'active') = 'active'
                       THEN coalesce(outstanding_balance, 0) ELSE 0 END
               ), 0)::DOUBLE AS outstanding_balance,
               count(*) FILTER (
                   WHERE coalesce(status, 'active') = 'active'
                     AND length(trim(coalesce(covenant_notes, ''))) > 0
               )::BIGINT AS facilities_with_covenants,
               count(*) FILTER (
                   WHERE coalesce(status, 'active') = 'active'
                     AND maturity_date < ?
               )::BIGINT AS matured_active_facilities
        FROM finance.debt_facilities
        """,
        [end_date],
    )
    wholesale = _one(
        conn,
        """
        SELECT
            (SELECT count(*) FROM wholesale.retail_accounts
             WHERE coalesce(status, 'active') = 'active')::BIGINT
                AS active_accounts,
            (SELECT count(*) FROM wholesale.retail_accounts
             WHERE coalesce(status, 'active') <> 'active')::BIGINT
                AS deteriorated_or_inactive_accounts,
            (SELECT count(*) FROM wholesale.placements
             WHERE coalesce(status, 'active') = 'active')::BIGINT
                AS active_placements,
            (SELECT count(*) FROM wholesale.chargebacks
             WHERE sim_date > ? - INTERVAL 35 DAY
               AND sim_date <= ?)::BIGINT AS chargebacks_35d,
            (SELECT coalesce(sum(amount), 0)::DOUBLE
             FROM wholesale.chargebacks
             WHERE sim_date > ? - INTERVAL 35 DAY
               AND sim_date <= ?) AS chargeback_amount_35d,
            (SELECT count(*) FROM wholesale.chargebacks
             WHERE coalesce(status, 'open') NOT IN ('resolved', 'reversed')
               AND resolved_date IS NULL)::BIGINT AS unresolved_chargebacks
        """,
        [end_date, end_date, end_date, end_date],
    )
    product_lifecycle = _one(
        conn,
        """
        SELECT count(*) FILTER (
                   WHERE coalesce(is_active, true)
               )::BIGINT AS active_skus,
               count(*) FILTER (
                   WHERE launch_date > ? - INTERVAL 35 DAY
                     AND launch_date <= ?
               )::BIGINT AS launched_skus_35d,
               count(*) FILTER (
                   WHERE discontinued_date > ? - INTERVAL 35 DAY
                     AND discontinued_date <= ?
               )::BIGINT AS discontinued_skus_35d,
               count(*) FILTER (
                   WHERE not coalesce(is_active, true)
               )::BIGINT AS total_discontinued_skus,
               (SELECT count(*) FROM ops.supplier_quote_commitments
                WHERE status = 'pending')::BIGINT AS pending_supplier_quotes,
               (SELECT count(*) FROM ops.supplier_quote_commitments
                WHERE status = 'accepted')::BIGINT AS accepted_supplier_quotes,
               (SELECT count(*) FROM ops.supplier_quote_commitments
                WHERE status = 'rejected')::BIGINT AS rejected_supplier_quotes,
               (SELECT coalesce(sum(tooling_cost), 0)::DOUBLE
                FROM ops.supplier_quote_commitments
                WHERE status = 'pending')
                   AS unresolved_supplier_quote_tooling_exposure,
               (SELECT coalesce(sum(tooling_cost), 0)::DOUBLE
                FROM ops.supplier_quote_commitments
                WHERE status = 'accepted')
                   AS accepted_supplier_quote_tooling_commitment,
               (SELECT coalesce(sum(tooling_cost), 0)::DOUBLE
                FROM ops.supplier_quote_commitments
                WHERE status = 'rejected')
                   AS rejected_supplier_quote_tooling_exposure
        FROM catalog.skus
        """,
        [end_date, end_date, end_date, end_date],
    )
    receiving = _one(
        conn,
        """
        SELECT count(*) FILTER (
                   WHERE status = 'arrived' AND discharge_date IS NULL
               )::BIGINT AS arrived_undischarged_containers,
               coalesce(sum(
                   CASE WHEN status = 'arrived' AND discharge_date IS NULL
                       THEN coalesce(shipped_qty, 0) ELSE 0 END
               ), 0)::BIGINT AS arrived_undischarged_units,
               coalesce(sum(
                   CASE WHEN status = 'arrived' AND discharge_date IS NULL
                       THEN coalesce(demurrage_cost, 0) ELSE 0 END
               ), 0)::DOUBLE AS active_demurrage_cost
        FROM ops.inbound_containers
        """,
    )
    warehouse_capacity = _one(
        conn,
        """
        SELECT shifts::BIGINT AS shifts,
               headcount_scheduled::BIGINT AS headcount_scheduled,
               units_receive_capacity::BIGINT AS units_receive_capacity,
               units_received_actual::BIGINT AS units_received_actual,
               pallet_capacity::BIGINT AS pallet_capacity,
               pallets_used::DOUBLE AS pallets_used,
               utilization_pct::DOUBLE AS utilization_pct
        FROM ops.warehouse_shifts
        WHERE sim_date <= ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [end_date],
    )
    return {
        **state,
        **pnl,
        **cash,
        **inventory,
        "ap": ap,
        "debt_and_covenants": debt,
        "wholesale": wholesale,
        "product_lifecycle": product_lifecycle,
        "receiving": receiving,
        "warehouse_capacity": warehouse_capacity,
    }


def run_gate(
    conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    *,
    explained_integrity_findings: dict[str, dict[str, Any]] | None = None,
    post_window_briefings: list[dict[str, Any]] | None = None,
) -> GateResult:
    observations: list[Observation] = []
    current = start_date
    while current <= end_date:
        if is_monday(current):
            observations.extend(
                observation
                for observation in detect_observations(conn, current)
                if observation.cadence == "weekly" or is_first_monday(current)
            )
        current += timedelta(days=1)
    observations = _mark_observation_visibility(conn, observations)
    attempts = extract_attempts(
        conn,
        start_date,
        end_date,
        post_window_briefings=post_window_briefings,
    )
    counts, phase_findings = _phase_findings(conn, start_date, end_date)
    raw_integrity_findings = _integrity_findings(conn, start_date, end_date)
    explained = explained_integrity_findings or {}
    return GateResult(
        start_date=start_date,
        end_date=end_date,
        cadence_counts=counts,
        chains=_build_chains(observations, attempts, start_date, end_date),
        attempts=attempts,
        memo_mismatches=find_memo_mismatches(conn, start_date, end_date),
        phase_findings=phase_findings,
        integrity_findings=[
            finding
            for finding in raw_integrity_findings
            if finding not in explained
        ],
        model_stats=_model_stats(conn, start_date, end_date),
        final_state=_final_state(conn, end_date),
        explained_integrity_findings=[
            explained[finding]
            for finding in raw_integrity_findings
            if finding in explained
        ],
    )




__all__ = [
    "Attempt",
    "ExceptionChain",
    "GateResult",
    "MemoMismatch",
    "Observation",
    "classify_resumable_line_stop",
    "detect_observations",
    "extract_attempts",
    "find_memo_mismatches",
    "run_gate",
    "write_artifacts",
]
