"""Deterministic acceptance evidence for Marketing and Product capacity."""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from agentic_company.agents import (
    dashboard_finance,
    dashboard_product,
    negotiation,
)
from agentic_company.engine import (
    backoffice_capacity,
    marketing_capacity,
    product_capacity,
)
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import product_development, supplier_quote_integrity
from agentic_company.erp.liquidity import evaluate_liquidity_reservation
from agentic_company.erp.procure_to_pay import StructuralViolation
from agentic_company.simulation import run_tick
from agentic_company.state import read_state, write_state

from test_agents import START_DATE, build_world
from test_dm import _pending_supplier_quote, _record


pytestmark = pytest.mark.action_surface_acceptance


def _context(
    conn,
    sim_date: date,
    *,
    product_heads: int | None = None,
    variant_days: int | None = None,
    minimum_lead_factor: float | None = None,
):
    if product_heads is not None:
        conn.execute(
            "UPDATE hr.departments SET current_headcount = ? "
            "WHERE department_id = 'DEPT-PRODUCT'",
            [product_heads],
        )
    state = read_state(conn)
    assert state is not None
    tick = TickContext.load(conn, state.seed, state.company_profile)
    params = resolve_params(conn, sim_date, persist=False)
    backoffice_updates = {}
    if variant_days is not None:
        backoffice_updates["product_variant_development_days"] = variant_days
    if minimum_lead_factor is not None:
        backoffice_updates["product_min_lead_time_factor"] = (
            minimum_lead_factor
        )
    if backoffice_updates:
        params = params.model_copy(
            update={
                "backoffice": params.backoffice.model_copy(
                    update=backoffice_updates
                )
            }
        )
    ctx = build_day_context(tick, sim_date, params)
    backoffice_capacity.run_day(ctx)
    return ctx


def _product_with_sibling(conn) -> str:
    row = conn.execute(
        "SELECT p.product_id FROM catalog.products p "
        "WHERE coalesce(p.status, 'active') = 'active' "
        "AND EXISTS (SELECT 1 FROM catalog.skus s "
        "            WHERE s.product_id = p.product_id "
        "              AND coalesce(s.is_active, true)) "
        "ORDER BY p.product_id LIMIT 1"
    ).fetchone()
    assert row is not None
    return str(row[0])


def test_marketing_overflow_haircut_preserves_actual_dollars() -> None:
    effective, result = marketing_capacity.execute_spend(
        {"paid_search": 2_000.0, "paid_social": 1_000.0},
        monthly_capacity=50_000.0,
        overflow_efficiency=0.4,
    )

    assert result.actual_spend == pytest.approx(3_000.0)
    assert result.managed_spend == pytest.approx(50_000.0 / 30.0)
    assert result.overflow_spend == pytest.approx(4_000.0 / 3.0)
    assert result.effective_spend == pytest.approx(2_200.0)
    assert sum(effective.values()) == pytest.approx(2_200.0)
    assert effective["paid_search"] / effective["paid_social"] == pytest.approx(
        2.0
    )


def test_marketing_adstock_uses_historical_daily_capacity(tmp_path) -> None:
    conn = build_world(tmp_path, "marketing-capacity.duckdb")
    spend_day = START_DATE
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 1 "
        "WHERE department_id = 'DEPT-MARKETING'"
    )
    ctx = _context(conn, spend_day)
    effective = marketing_capacity.execute_current_spend(
        ctx,
        {"paid_search": 2_000.0, "paid_social": 1_000.0},
    )
    conn.executemany(
        "INSERT INTO marketing.ad_spend_daily "
        "(sim_date, channel, spend) VALUES (?, ?, ?)",
        [
            (spend_day, "paid_search", 2_000.0),
            (spend_day, "paid_social", 1_000.0),
        ],
    )

    carry = marketing_capacity.effective_adstock_carry(
        conn,
        start_date=spend_day,
        end_date=spend_day + timedelta(days=1),
        channel_decay={"paid_search": 0.5, "paid_social": 0.5},
        overflow_efficiency=0.4,
    )

    assert ctx.metrics["marketing_overflow_spend"] == pytest.approx(1_333.33)
    assert sum(effective.values()) == pytest.approx(2_200.0)
    assert sum(carry.values()) == pytest.approx(1_100.0)
    assert conn.execute(
        "SELECT sum(spend)::DOUBLE FROM marketing.ad_spend_daily"
    ).fetchone()[0] == pytest.approx(3_000.0)
    conn.close()


def test_product_queue_is_fifo_and_waits_for_a_whole_spare_head(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "product-fifo.duckdb")
    product_id = _product_with_sibling(conn)
    day = START_DATE
    active_skus = int(
        conn.execute(
            "SELECT count(*) FROM catalog.skus WHERE coalesce(is_active, true) "
            "AND (launch_date IS NULL OR launch_date <= ?) "
            "AND (discontinued_date IS NULL OR discontinued_date >= ?)",
            [day, day],
        ).fetchone()[0]
    )
    # This creates exactly one whole development slot.
    heads = math.ceil(active_skus / 6) + 1
    for command_id, name in (("A", "Alpine"), ("B", "Boreal")):
        result = product_development.queue_variant(
            conn,
            sim_date=day,
            command_id=command_id,
            decision_id="DEC-PRODUCT-CAPACITY",
            product_id=product_id,
            variant_name=name,
            target_price=None,
        )
        assert result.status == "queued"
    replay = product_development.queue_variant(
        conn,
        sim_date=day,
        command_id="A",
        decision_id="DEC-PRODUCT-CAPACITY",
        product_id=product_id,
        variant_name="Alpine",
        target_price=None,
    )
    assert (replay.status, replay.changed) == ("queued", False)
    with pytest.raises(ValueError, match="identity collision"):
        product_development.queue_variant(
            conn,
            sim_date=day,
            command_id="A",
            decision_id="DEC-PRODUCT-CAPACITY",
            product_id=product_id,
            variant_name="Altered",
            target_price=None,
        )
    duplicate = product_development.queue_variant(
        conn,
        sim_date=day,
        command_id="C",
        decision_id="DEC-PRODUCT-CAPACITY",
        product_id=product_id,
        variant_name="Alpine",
        target_price=None,
    )
    assert duplicate.reason_code == "variant_exists"

    ctx = _context(
        conn,
        day,
        product_heads=heads,
        variant_days=3,
        minimum_lead_factor=1.0,
    )
    product_capacity.run_day(ctx)

    assert conn.execute(
        "SELECT development_id, status FROM ops.product_development_queue "
        "ORDER BY development_id"
    ).fetchall() == [("DEV-A", "developing"), ("DEV-B", "queued")]
    assert ctx.metrics["product_development_slots"] == 1
    conn.close()


def test_product_variant_materializes_only_after_development(tmp_path) -> None:
    conn = build_world(tmp_path, "product-materialization.duckdb")
    product_id = _product_with_sibling(conn)
    day = START_DATE
    result = product_development.queue_variant(
        conn,
        sim_date=day,
        command_id="MAT",
        decision_id="DEC-PRODUCT-MATERIALIZE",
        product_id=product_id,
        variant_name="Moraine",
        target_price=79.0,
    )
    assert result.status == "queued"

    start_ctx = _context(
        conn,
        day,
        product_heads=10,
        variant_days=2,
        minimum_lead_factor=1.0,
    )
    product_capacity.run_day(start_ctx)
    assert conn.execute(
        "SELECT count(*) FROM catalog.skus "
        "WHERE product_id = ? AND colorway = 'Moraine'",
        [product_id],
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT status, planned_completion_date "
        "FROM ops.product_development_queue WHERE development_id = 'DEV-MAT'"
    ).fetchone() == ("developing", day + timedelta(days=2))

    completion_ctx = _context(
        conn,
        day + timedelta(days=2),
        product_heads=10,
        variant_days=2,
        minimum_lead_factor=1.0,
    )
    product_capacity.run_day(completion_ctx)
    queue_row = conn.execute(
        "SELECT status, completed_date, materialized_sku "
        "FROM ops.product_development_queue WHERE development_id = 'DEV-MAT'"
    ).fetchone()
    assert queue_row[0:2] == ("completed", day + timedelta(days=2))
    assert queue_row[2]
    assert conn.execute(
        "SELECT created_sim_date, launch_date, list_price::DOUBLE "
        "FROM catalog.skus "
        "WHERE sku = ?",
        [queue_row[2]],
    ).fetchone() == (
        day + timedelta(days=2),
        day + timedelta(days=77),
        pytest.approx(79.0),
    )
    conn.close()


def test_failed_variant_records_reason_and_allows_a_repaired_new_attempt(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "product-terminal-failure.duckdb")
    product_id = _product_with_sibling(conn)
    day = START_DATE
    queued = product_development.queue_variant(
        conn,
        sim_date=day,
        command_id="FAIL-ONCE",
        decision_id="DEC-PRODUCT-FAILURE",
        product_id=product_id,
        variant_name="Terminal Variant",
        target_price=79.0,
    )
    start_ctx = _context(
        conn,
        day,
        product_heads=10,
        variant_days=1,
        minimum_lead_factor=1.0,
    )
    product_capacity.run_day(start_ctx)
    conn.execute(
        "UPDATE catalog.products SET status = 'inactive' WHERE product_id = ?",
        [product_id],
    )

    completion_day = day + timedelta(days=1)
    product_capacity.run_day(
        _context(
            conn,
            completion_day,
            product_heads=10,
            variant_days=1,
            minimum_lead_factor=1.0,
        )
    )

    assert conn.execute(
        "SELECT status, failure_reason_code, materialized_sku "
        "FROM ops.product_development_queue WHERE development_id = ?",
        [queued.development_id],
    ).fetchone() == ("failed", "inactive_product", None)
    assert product_development.complete_development(
        conn,
        sim_date=completion_day,
        development_id=queued.development_id,
        outcome="failed",
        materialized_sku=None,
        failure_reason_code="inactive_product",
    ) is False
    assert "failed / inactive_product" in dashboard_product.render_product(
        conn, completion_day + timedelta(days=1)
    )

    replay = product_development.queue_variant(
        conn,
        sim_date=day,
        command_id="FAIL-ONCE",
        decision_id="DEC-PRODUCT-FAILURE",
        product_id=product_id,
        variant_name="Terminal Variant",
        target_price=79.0,
    )
    assert (replay.status, replay.reason_code, replay.changed) == (
        "failed",
        "inactive_product",
        False,
    )

    conn.execute(
        "UPDATE catalog.products SET status = 'active' WHERE product_id = ?",
        [product_id],
    )
    retry = product_development.queue_variant(
        conn,
        sim_date=completion_day,
        command_id="FAIL-AGAIN",
        decision_id="DEC-PRODUCT-FAILURE-AGAIN",
        product_id=product_id,
        variant_name="Terminal Variant",
        target_price=79.0,
    )
    assert (retry.status, retry.reason_code, retry.changed) == (
        "queued",
        "queued_for_development",
        True,
    )
    assert conn.execute(
        "SELECT status FROM ops.product_development_queue "
        "WHERE product_id = ? AND proposed_name = 'Terminal Variant' "
        "ORDER BY development_id",
        [product_id],
    ).fetchall() == [("queued",), ("failed",)]
    product_development.assert_consistent(conn)
    conn.close()


def test_product_development_day_commit_rejects_unhandled_due_work(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "product-due-invariant.duckdb")
    product_id = _product_with_sibling(conn)
    day = START_DATE
    queued = product_development.queue_variant(
        conn,
        sim_date=day,
        command_id="DUE",
        decision_id="DEC-PRODUCT-DUE",
        product_id=product_id,
        variant_name="Due Variant",
        target_price=79.0,
    )
    product_development.start_queued(
        conn,
        sim_date=day,
        available_slots=1,
        total_slots=1,
        platform_days=1,
        variant_days=1,
        minimum_lead_factor=1.0,
    )
    product_development.assert_consistent(conn)

    with pytest.raises(
        StructuralViolation,
        match="received no completion or deferral outcome",
    ):
        product_development.assert_day_commit_consistent(
            conn, day + timedelta(days=1)
        )

    conn.execute(
        "UPDATE ops.product_development_queue SET started_date = NULL "
        "WHERE development_id = ?",
        [queued.development_id],
    )
    with pytest.raises(
        StructuralViolation,
        match="developing state is incomplete",
    ):
        product_development.assert_consistent(conn)
    conn.close()


def test_platform_authorizations_reserve_liquidity_without_double_spend(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "platform-reservation.duckdb")
    authority_day = START_DATE
    conn.execute(
        "UPDATE finance.cash_daily SET available_liquidity = 850000 "
        "WHERE sim_date < ?",
        [START_DATE],
    )
    identifiers: dict[str, str] = {}

    def authorize(current_conn, sim_date):
        quote_a, proposal_a = _pending_supplier_quote(
            current_conn, sim_date, "RESERVE-A"
        )
        quote_b, proposal_b = _pending_supplier_quote(
            current_conn, sim_date, "RESERVE-B"
        )
        identifiers.update(quote_a=quote_a, quote_b=quote_b)
        _record(
            current_conn,
            sim_date,
            "ceo",
            "ceo_decision",
            {
                "capex_authorizations": [
                    {
                        "quote_id": quote_a,
                        "proposal_id": proposal_a,
                        "max_amount": 61_000.0,
                    },
                    {
                        "quote_id": quote_b,
                        "proposal_id": proposal_b,
                        "max_amount": 61_000.0,
                    },
                ]
            },
        )
        negotiation._apply_capex_authorizations(current_conn, sim_date)

    run_tick(
        conn,
        1,
        on_weekly_agents=authorize,
        run_sanity=False,
        echo_sanity=False,
    )
    quote_a = identifiers["quote_a"]
    quote_b = identifiers["quote_b"]

    assert conn.execute(
        "SELECT quote_id, status, reason_code "
        "FROM ops.supplier_quote_commitments "
        "WHERE quote_id IN (?, ?) ORDER BY quote_id",
        [quote_a, quote_b],
    ).fetchall() == sorted(
        [
            (quote_a, "developing", "queued_for_development"),
            (quote_b, "pending", "cash_blocked"),
        ]
    )
    reservation = evaluate_liquidity_reservation(
        conn, authority_day + timedelta(days=1), 0.0
    )
    assert reservation.committed_spend == pytest.approx(61_000.0)
    supplier_quote_integrity.assert_consistent(conn)

    def authority_fingerprint():
        return (
            conn.execute(
                "SELECT quote_id, status, reason_code, authorized_max_amount, "
                "authority_decision_id, authority_date "
                "FROM ops.supplier_quote_commitments ORDER BY quote_id"
            ).fetchall(),
            conn.execute(
                "SELECT development_id, status, started_date, "
                "planned_completion_date FROM ops.product_development_queue "
                "ORDER BY development_id"
            ).fetchall(),
            conn.execute(
                "SELECT event_type, outcome, reason_code, document_id "
                "FROM workflow.events "
                "WHERE event_type IN ('supplier_quote_commitment', "
                "'supplier_quote_authority') "
                "ORDER BY event_type, document_id"
            ).fetchall(),
        )

    authority_state = authority_fingerprint()
    write_state(conn, sim_date=authority_day - timedelta(days=1))
    run_tick(
        conn,
        1,
        on_weekly_agents=authorize,
        run_sanity=False,
        echo_sanity=False,
    )
    assert authority_fingerprint() == authority_state
    supplier_quote_integrity.assert_consistent(conn)

    completion_day = conn.execute(
        "SELECT planned_completion_date "
        "FROM ops.product_development_queue WHERE source_id = ?",
        [quote_a],
    ).fetchone()[0]
    assert completion_day > authority_day
    run_tick(
        conn,
        (completion_day - authority_day).days,
        run_sanity=False,
        echo_sanity=False,
    )
    supplier_quote_integrity.assert_consistent(conn)

    def completion_fingerprint():
        return (
            conn.execute(
                "SELECT status, reason_code, resolved_date, product_id, "
                "materialized_sku, capex_id "
                "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
                [quote_a],
            ).fetchone(),
            conn.execute(
                "SELECT status, completed_date, materialized_sku "
                "FROM ops.product_development_queue WHERE source_id = ?",
                [quote_a],
            ).fetchone(),
            conn.execute(
                "SELECT account_code, debit, credit FROM finance.gl_entries "
                "WHERE sim_date = ? AND ref_type = 'capex' "
                "ORDER BY account_code",
                [completion_day],
            ).fetchall(),
            conn.execute(
                "SELECT cash_out_capex FROM finance.cash_daily "
                "WHERE sim_date = ?",
                [completion_day],
            ).fetchone(),
        )

    completed_state = completion_fingerprint()
    assert completed_state[0][0:3] == (
        "accepted",
        "applied",
        completion_day,
    )
    assert completed_state[1][0:2] == ("completed", completion_day)
    assert float(completed_state[3][0]) == pytest.approx(-61_000.0)

    write_state(conn, sim_date=completion_day - timedelta(days=1))
    run_tick(conn, 1, run_sanity=False, echo_sanity=False)
    assert completion_fingerprint() == completed_state
    supplier_quote_integrity.assert_consistent(conn)
    conn.close()


def test_platform_completion_cash_erosion_defers_then_retries_with_funding(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "platform-completion-funding.duckdb")
    authority_day = START_DATE
    identifiers: dict[str, str] = {}

    def authorize(current_conn, sim_date):
        quote_id, proposal_id = _pending_supplier_quote(
            current_conn, sim_date, "COMPLETION-FUNDING"
        )
        identifiers.update(quote_id=quote_id, proposal_id=proposal_id)
        _record(
            current_conn,
            sim_date,
            "ceo",
            "ceo_decision",
            {
                "capex_authorizations": [
                    {
                        "quote_id": quote_id,
                        "proposal_id": proposal_id,
                        "max_amount": 61_000.0,
                    }
                ]
            },
        )
        negotiation._apply_capex_authorizations(current_conn, sim_date)

    run_tick(
        conn,
        1,
        on_weekly_agents=authorize,
        run_sanity=False,
        echo_sanity=False,
    )
    quote_id = identifiers["quote_id"]
    completion_day = conn.execute(
        "SELECT planned_completion_date "
        "FROM ops.product_development_queue WHERE source_id = ?",
        [quote_id],
    ).fetchone()[0]
    run_tick(
        conn,
        (completion_day - authority_day).days - 1,
        run_sanity=False,
        echo_sanity=False,
    )

    prior_day = completion_day - timedelta(days=1)
    conn.execute(
        "UPDATE finance.cash_daily SET available_liquidity = 800000 "
        "WHERE sim_date = ?",
        [prior_day],
    )
    run_tick(conn, 1, run_sanity=False, echo_sanity=False)

    def deferred_fingerprint():
        return (
            conn.execute(
                "SELECT status, reason_code, resolved_date, capex_id "
                "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
                [quote_id],
            ).fetchone(),
            conn.execute(
                "SELECT status, completed_date, last_updated_date, "
                "materialized_sku "
                "FROM ops.product_development_queue WHERE source_id = ?",
                [quote_id],
            ).fetchone(),
            conn.execute(
                "SELECT sim_date, outcome, reason_code, detail "
                "FROM workflow.events "
                "WHERE event_type = 'product_development_completion' "
                "AND document_id = ? ORDER BY sim_date",
                [f"DEV-{quote_id}"],
            ).fetchall(),
            conn.execute(
                "SELECT capex_id FROM finance.capex "
                "WHERE ref_id LIKE 'TOOL-%' AND sim_date = ?",
                [completion_day],
            ).fetchall(),
        )

    deferred_state = deferred_fingerprint()
    assert deferred_state[0] == (
        "developing",
        "queued_for_development",
        None,
        None,
    )
    assert deferred_state[1] == (
        "developing",
        None,
        completion_day,
        None,
    )
    assert len(deferred_state[2]) == 1
    assert deferred_state[2][0][0:3] == (
        completion_day,
        "deferred",
        "cash_blocked",
    )
    assert deferred_state[3] == []
    assert conn.execute(
        "SELECT coalesce(cash_out_capex, 0)::DOUBLE "
        "FROM finance.cash_daily WHERE sim_date = ?",
        [completion_day],
    ).fetchone()[0] == pytest.approx(0.0)
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE sim_date = ? AND ref_type = 'capex'",
        [completion_day],
    ).fetchone()[0] == 0
    product_development.assert_consistent(conn)
    supplier_quote_integrity.assert_consistent(conn)

    next_briefing_day = completion_day + timedelta(days=1)
    product_brief = dashboard_product.render_product(
        conn, next_briefing_day
    )
    finance_brief = dashboard_finance.render_finance(
        conn, next_briefing_day
    )
    assert "Development completions awaiting funding" in product_brief
    assert quote_id in product_brief
    assert "Tooling completions blocked by current liquidity" in finance_brief
    assert "cash_blocked" in finance_brief

    write_state(conn, sim_date=prior_day)
    run_tick(conn, 1, run_sanity=False, echo_sanity=False)
    assert deferred_fingerprint() == deferred_state

    conn.execute(
        "UPDATE finance.cash_daily SET available_liquidity = 1000000 "
        "WHERE sim_date = ?",
        [completion_day],
    )
    funded_day = completion_day + timedelta(days=1)
    run_tick(conn, 1, run_sanity=False, echo_sanity=False)

    quote = conn.execute(
        "SELECT status, reason_code, resolved_date, capex_id "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone()
    assert quote[0:3] == ("accepted", "applied", funded_day)
    assert quote[3]
    assert conn.execute(
        "SELECT sim_date, amount::DOUBLE FROM finance.capex "
        "WHERE capex_id = ?",
        [quote[3]],
    ).fetchone() == (funded_day, pytest.approx(61_000.0))
    assert conn.execute(
        "SELECT cash_out_capex::DOUBLE FROM finance.cash_daily "
        "WHERE sim_date = ?",
        [funded_day],
    ).fetchone()[0] == pytest.approx(-61_000.0)
    product_development.assert_consistent(conn)
    supplier_quote_integrity.assert_consistent(conn)
    conn.close()
