from __future__ import annotations

from datetime import timedelta
from hashlib import sha256

import pytest

from agentic_company.agents import negotiation
from agentic_company.agents.dm_schemas import SupplierQualificationOutcome
from agentic_company.erp import crisis_actions, supplier_quote_integrity
from agentic_company.erp.procure_to_pay import StructuralViolation
from agentic_company.simulation import run_tick

from test_agents import START_DATE, build_world
from test_dm import _pending_supplier_quote, _record


pytestmark = pytest.mark.action_surface_acceptance


def _accepted_quote_world(tmp_path, *, concurrent_qualification: bool = False):
    conn = build_world(tmp_path, "supplier-lifecycle-integrity.duckdb")
    run_tick(conn, 1, echo_sanity=False)
    authority_day = START_DATE + timedelta(days=1)
    quote_id, proposal_id = _pending_supplier_quote(
        conn, START_DATE, "INTEGRITY"
    )
    _record(
        conn,
        authority_day,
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
    negotiation._apply_capex_authorizations(conn, authority_day)
    run_tick(conn, 1, echo_sanity=False)
    completion_day = conn.execute(
        "SELECT planned_completion_date "
        "FROM ops.product_development_queue WHERE source_id = ?",
        [quote_id],
    ).fetchone()[0]
    if concurrent_qualification:
        crisis_actions.accept_supplier_qualification(
            conn,
            sim_date=completion_day,
            negotiation_id="NEG-CONCURRENT-QUALIFICATION",
            decision_id="DEC-CONCURRENT-QUALIFICATION",
            sku="SKU-0101",
            supplier_id="SUP-002",
            outcome=SupplierQualificationOutcome(
                approved=True,
                unit_cost=14.50,
                moq_units=1_500,
                lead_time_days=42,
                deposit_pct=0.40,
                payment_terms_days=15,
                sampling_fee=5_000,
                tooling_transfer_cost=25_000,
                qualification_lead_days=28,
                narrative="Accepted alongside platform tooling.",
            ),
        )
    run_tick(
        conn,
        (completion_day - authority_day).days,
        run_sanity=False,
        echo_sanity=False,
    )
    return conn, completion_day, quote_id


def test_supplier_quote_integrity_accepts_exact_pending_and_materialized_graphs(
    tmp_path,
):
    pending = build_world(tmp_path, "supplier-pending-integrity.duckdb")
    quote_id, _ = _pending_supplier_quote(
        pending, START_DATE, "PENDING-INTEGRITY"
    )
    supplier_quote_integrity.assert_consistent(pending)
    assert pending.execute(
        "SELECT status FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone()[0] == "pending"
    pending.close()

    conn, authority_day, _ = _accepted_quote_world(tmp_path)
    supplier_quote_integrity.assert_day_commit_consistent(
        conn, authority_day
    )
    supplier_quote_integrity.assert_consistent(conn)
    conn.close()


def test_supplier_quote_cash_bucket_allows_concurrent_qualification_tooling(
    tmp_path,
):
    conn, completion_day, _ = _accepted_quote_world(
        tmp_path,
        concurrent_qualification=True,
    )

    supplier_quote_integrity.assert_day_commit_consistent(
        conn,
        completion_day,
    )
    assert conn.execute(
        "SELECT count(DISTINCT ref_type) FROM finance.gl_entries "
        "WHERE sim_date = ? AND account_code = '1500' "
        "AND ref_type IN ('capex', 'supplier_qualification_tooling')",
        [completion_day],
    ).fetchone() == (2,)
    conn.close()


def test_supplier_quote_integrity_rejects_graph_event_and_accounting_corruption(
    tmp_path,
):
    conn, authority_day, quote_id = _accepted_quote_world(tmp_path)
    sku, capex_id = conn.execute(
        "SELECT materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone()
    mutations = [
        (
            "UPDATE catalog.skus SET unit_cost = unit_cost + 1 "
            "WHERE sku = ?",
            [sku],
            "product or SKU economics",
        ),
        (
            "DELETE FROM workflow.events "
            "WHERE event_type = 'supplier_quote_authority' "
            "AND correlation_id = ?",
            [quote_id],
            "authority outcome",
        ),
        (
            "UPDATE finance.capex SET amount = amount + 1 "
            "WHERE capex_id = ?",
            [capex_id],
            "capex document",
        ),
        (
            "UPDATE finance.cash_daily "
            "SET cash_out_capex = cash_out_capex + 1 "
            "WHERE sim_date = ?",
            [authority_day],
            "cash bucket",
        ),
    ]
    for sql, params, message in mutations:
        conn.execute("BEGIN")
        conn.execute(sql, params)
        with pytest.raises(StructuralViolation, match=message):
            supplier_quote_integrity.assert_consistent(conn)
        conn.execute("ROLLBACK")
    conn.close()


def test_pending_quote_cannot_hide_materialization_or_lose_creation_event(
    tmp_path,
):
    conn = build_world(tmp_path, "supplier-pending-corruption.duckdb")
    quote_id, _ = _pending_supplier_quote(
        conn, START_DATE, "PENDING-CORRUPTION"
    )
    digest = sha256(quote_id.encode("utf-8")).hexdigest()[:10].upper()
    conn.execute(
        "INSERT INTO catalog.products "
        "(product_id, name, status, created_sim_date) "
        "VALUES (?, 'Orphan materialization', 'active', ?)",
        [f"PRD-{digest}", START_DATE],
    )
    with pytest.raises(StructuralViolation, match="masquerades as materialized"):
        supplier_quote_integrity.assert_consistent(conn)
    conn.execute(
        "DELETE FROM catalog.products WHERE product_id = ?",
        [f"PRD-{digest}"],
    )
    conn.execute(
        "DELETE FROM workflow.events "
        "WHERE event_type = 'supplier_quote_commitment' "
        "AND document_id = ?",
        [quote_id],
    )
    with pytest.raises(StructuralViolation, match="quote-commitment event"):
        supplier_quote_integrity.assert_consistent(conn)
    conn.close()
