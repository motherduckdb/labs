from __future__ import annotations

from datetime import date
from decimal import Decimal

import duckdb

from agentic_company.db.migrate import init_db
from agentic_company.engine.ledger import Ledger
from agentic_company.erp.audit import record_event
from agentic_company.simulation import ENGINE_OUTPUT_TABLES, reset_engine_output, run_tick
from agentic_company.state import init_state, write_state
from fixtures import seed_fixture_world


def test_container_shipped_quantity_migration_is_additive(tmp_path):
    path = tmp_path / "container-migration.duckdb"
    legacy = duckdb.connect(str(path))
    legacy.execute("CREATE SCHEMA ops")
    legacy.execute(
        "CREATE TABLE ops.inbound_containers ("
        "container_id VARCHAR PRIMARY KEY, po_id VARCHAR, status VARCHAR)"
    )
    legacy.execute(
        "INSERT INTO ops.inbound_containers "
        "(container_id, po_id, status) "
        "VALUES ('CONT-MIGRATION', 'PO-MIGRATION', 'in_transit')"
    )
    legacy.close()

    migrated = init_db(path)
    try:
        assert migrated.execute(
            "SELECT po_id, status, shipped_qty FROM ops.inbound_containers "
            "WHERE container_id = 'CONT-MIGRATION'"
        ).fetchone() == ("PO-MIGRATION", "in_transit", None)
    finally:
        migrated.close()


def test_material_journal_names_its_document_and_causal_source(tmp_path):
    conn = init_db(tmp_path / "journal-provenance.duckdb")
    sim_date = date(2027, 2, 3)
    init_state(conn, sim_date, seed=41, run_id="RUN-JOURNAL-PROVENANCE")
    ledger = Ledger(sim_date)

    journal_id = ledger.post(
        "supplier_payment",
        [("2000", 125.0), ("1000", -125.0)],
        memo="partial payment on BILL-001",
        ref_type="supplier_bill",
        ref_id="BILL-001",
        cash_bucket="cash_out_ap",
        causation_type="command",
        causation_id="CMD-PAY-BILL-001-01",
        correlation_id="P2P-PO-001",
    )
    assert ledger.flush(conn) == 2

    rows = conn.execute(
        "SELECT DISTINCT journal_id, ref_type, ref_id, causation_type, "
        "causation_id, correlation_id FROM finance.gl_entries"
    ).fetchall()
    conn.close()

    assert rows == [
        (
            journal_id,
            "supplier_bill",
            "BILL-001",
            "command",
            "CMD-PAY-BILL-001-01",
            "P2P-PO-001",
        )
    ]


def _event(
    conn,
    *,
    event_id: str,
    sim_date: date,
    event_type: str,
    document_type: str,
    document_id: str,
    outcome: str,
    reason_code: str | None = None,
    detail: dict | None = None,
) -> None:
    record_event(
        conn,
        event_id=event_id,
        sim_date=sim_date,
        workflow="procure_to_pay",
        event_type=event_type,
        actor_type="agent",
        actor_id="finance",
        causation_type="command",
        causation_id=f"CMD-{event_id}",
        correlation_id=f"P2P-{document_id}",
        document_type=document_type,
        document_id=document_id,
        outcome=outcome,
        reason_code=reason_code,
        detail=detail,
    )


def test_p2p_outcomes_close_both_agent_feedback_loops_without_private_fields(tmp_path):
    from agentic_company.agents import dashboards

    conn = init_db(tmp_path / "feedback.duckdb")
    first_day = date(2026, 3, 2)
    seed_fixture_world(conn, first_day)
    outcome_day = first_day
    briefing_day = date(2026, 3, 9)

    _event(
        conn,
        event_id="EVT-REQUEST-ACCEPTED",
        sim_date=outcome_day,
        event_type="purchase_request_approved",
        document_type="purchase_request",
        document_id="POR-ACCEPTED",
        outcome="accepted",
        detail={
            "approved_qty": 800,
            "private_reasoning": "PRIVATE-ACCEPTANCE-SECRET",
        },
    )
    _event(
        conn,
        event_id="EVT-REQUEST-REJECTED",
        sim_date=outcome_day,
        event_type="purchase_request_denied",
        document_type="purchase_request",
        document_id="POR-REJECTED",
        outcome="rejected",
        reason_code="insufficient_liquidity",
        detail={"ground_truth": {"rationale": "PRIVATE-REJECTION-SECRET"}},
    )
    _event(
        conn,
        event_id="EVT-CONTAINER-DELAYED",
        sim_date=outcome_day,
        event_type="container_arrival_delayed",
        document_type="container",
        document_id="CONT-DELAYED",
        outcome="delayed",
        reason_code="supplier_delay",
        detail={"private_notes": "PRIVATE-SUPPLIER-SECRET"},
    )
    _event(
        conn,
        event_id="EVT-PAYMENT-DELAYED",
        sim_date=outcome_day,
        event_type="supplier_bill_payment_delayed",
        document_type="supplier_bill",
        document_id="BILL-DELAYED",
        outcome="delayed",
        reason_code="liquidity_delay",
        detail={"payload": {"private": "PRIVATE-PAYMENT-SECRET"}},
    )

    supply = dashboards.render_briefing("supply_chain", conn, briefing_day)
    finance = dashboards.render_briefing("finance", conn, briefing_day)
    persisted_details = " ".join(
        row[0] or ""
        for row in conn.execute(
            "SELECT detail FROM workflow.events ORDER BY event_id"
        ).fetchall()
    )
    conn.close()

    for briefing in (supply, finance):
        assert "POR-ACCEPTED" in briefing
        assert "accepted" in briefing
        assert "POR-REJECTED" in briefing
        assert "rejected" in briefing
        assert "insufficient_liquidity" in briefing
        assert "PRIVATE-" not in briefing

    assert "CONT-DELAYED" in supply
    assert "delayed" in supply
    assert "supplier_delay" in supply
    assert "BILL-DELAYED" in finance
    assert "delayed" in finance
    assert "liquidity_delay" in finance
    assert "PRIVATE-" not in persisted_details


def test_reset_owns_causal_events_and_payment_documents(tmp_path):
    conn = init_db(tmp_path / "reset.duckdb")
    sim_date = date(2027, 2, 3)
    init_state(conn, sim_date, seed=41, run_id="RUN-RESET-ERP")

    table_dates = dict(ENGINE_OUTPUT_TABLES)
    assert table_dates["workflow.events"] == "sim_date"
    assert table_dates["finance.ap_payments"] == "sim_date"

    _event(
        conn,
        event_id="EVT-RESET",
        sim_date=sim_date,
        event_type="supplier_bill_paid",
        document_type="supplier_bill",
        document_id="BILL-RESET",
        outcome="accepted",
    )
    conn.execute(
        "INSERT INTO finance.ap_payments "
        "(payment_id, sim_date, bill_id, payment_date, amount, status, "
        " causation_type, causation_id, correlation_id) "
        "VALUES ('PAY-RESET', ?, 'BILL-RESET', ?, 125.00, 'posted', "
        "        'command', 'CMD-PAY-RESET', 'P2P-BILL-RESET')",
        [sim_date, sim_date],
    )
    conn.execute(
        """
        INSERT INTO ops.supplier_quote_commitments
        (quote_id, proposal_id, proposal_decision_id, negotiation_id,
         quote_date, supplier_id, proposed_sku, unit_cost, tooling_cost,
         moq_units, lead_time_days, deposit_pct, payment_terms_days,
         target_price, proposal_payload, status, reason_code)
        VALUES ('QUOTE-RESET', 'PROP-RESET', 'DEC-RESET', 'NEG-RESET',
                ?, 'SUP-001', 'SKU-RESET', 10, 50000, 1000, 30, 0.3,
                30, 30, '{}', 'pending', 'awaiting_capex_authority')
        """,
        [sim_date],
    )

    assert reset_engine_output(conn) == 3
    assert conn.execute("SELECT count(*) FROM workflow.events").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM finance.ap_payments").fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM ops.supplier_quote_commitments"
    ).fetchone() == (0,)
    conn.close()


def test_replaying_a_day_regenerates_payment_and_events_without_duplicates(tmp_path):
    conn = init_db(tmp_path / "payment-replay.duckdb")
    first_day = date(2026, 3, 2)
    opening_day = seed_fixture_world(conn, first_day)
    bill_id = "BILL-REPLAY"
    correlation_id = "PO-REPLAY"
    request_id = "POR-REPLAY"
    expected_ship = date(2026, 4, 15)
    expected_arrival = date(2026, 5, 15)
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        " freight_mode, freight_cost, deposit_amount, balance_amount, order_date, "
        " expected_ship_date, expected_arrival_date, status, approved_by, "
        " base_ship_date) "
        "VALUES (?, ?, 'SUP-001', 'SKU-0101', 10, 12.50, 125.00, "
        "        'ocean', 0, 0, 125.00, ?, ?, ?, 'in_production', 'finance', ?)",
        [
            correlation_id,
            opening_day,
            opening_day,
            expected_ship,
            expected_arrival,
            expected_ship,
        ],
    )
    conn.execute(
        "INSERT INTO ops.po_requests "
        "(po_request_id, sim_date, sku, qty, supplier_id, freight_mode, "
        " requested_by, est_unit_cost, est_freight_cost, est_total_cost, "
        " request_type, status, decided_by, approved_date, approved_by, "
        " released_date, po_id) "
        "VALUES (?, ?, 'SKU-0101', 10, 'SUP-001', 'ocean', "
        "        'supply_chain', 12.50, 0, 125.00, 'within_otb', 'released', "
        "        'finance', ?, 'finance', ?, ?)",
        [
            request_id,
            opening_day,
            opening_day,
            opening_day,
            correlation_id,
        ],
    )
    conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id, sim_date, vendor_type, supplier_id, ref_type, ref_id, "
        " bill_date, due_date, amount, amount_paid, status) "
        "VALUES (?, ?, 'supplier', 'SUP-001', 'purchase_order', ?, "
        "        ?, ?, 125.00, 0, 'open')",
        [bill_id, opening_day, correlation_id, opening_day, first_day],
    )

    run_tick(conn, 1, run_sanity=False)

    def payment_snapshot():
        return conn.execute(
            "SELECT payment_id, sim_date, bill_id, payment_date, amount, status, "
            "journal_id, causation_type, causation_id, correlation_id "
            "FROM finance.ap_payments WHERE bill_id = ? ORDER BY payment_id",
            [bill_id],
        ).fetchall()

    def event_snapshot():
        return conn.execute(
            "SELECT event_id, run_id, sim_date, event_type, causation_type, "
            "causation_id, correlation_id, document_type, document_id, outcome, "
            "reason_code, detail FROM workflow.events WHERE correlation_id = ? "
            "ORDER BY event_id",
            [request_id],
        ).fetchall()

    first_payments = payment_snapshot()
    first_events = event_snapshot()
    assert len(first_payments) == 1
    assert first_payments[0][4] == Decimal("125.00")
    assert len(first_events) == 2
    assert {row[3] for row in first_events} == {
        "bill_became_due",
        "pay_supplier_bill",
    }
    assert conn.execute(
        "SELECT amount_paid, paid_date, status FROM finance.ap_bills WHERE bill_id = ?",
        [bill_id],
    ).fetchone() == (Decimal("125.00"), first_day, "paid")

    # Rewind only the control-plane clock. The day runner must reverse mutable
    # P2P parents, purge dated children, and reproduce the same deterministic
    # identities before it commits the replay.
    write_state(conn, sim_date=opening_day)
    run_tick(conn, 1, run_sanity=False)

    assert payment_snapshot() == first_payments
    assert event_snapshot() == first_events
    assert conn.execute(
        "SELECT count(*), count(DISTINCT payment_id) "
        "FROM finance.ap_payments WHERE bill_id = ?",
        [bill_id],
    ).fetchone() == (1, 1)
    assert conn.execute(
            "SELECT count(*), count(DISTINCT event_id) "
            "FROM workflow.events WHERE correlation_id = ?",
            [request_id],
        ).fetchone() == (2, 2)
    assert conn.execute(
        "SELECT amount_paid, paid_date, status FROM finance.ap_bills WHERE bill_id = ?",
        [bill_id],
    ).fetchone() == (Decimal("125.00"), first_day, "paid")
    conn.close()
