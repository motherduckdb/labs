from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world

from agentic_company.agents.schemas import (
    LineReviewOutcome,
    NewAccountOutcome,
    SupplierQuote,
)
from agentic_company.db.migrate import init_db
from agentic_company.engine.replay_state import (
    REPLAY_MUTABLE_TABLES,
    REPLAY_VERIFICATION_TABLES,
    capture_before_day,
    restore_before_day,
)
from agentic_company.erp import (
    account_prospects,
    financing,
    line_review,
    supplier_quote,
)
from agentic_company.erp.audit import record_event
from agentic_company.simulation import _purge_day, run_tick
from agentic_company.state import read_state, write_state


START = date(2026, 3, 3)

pytestmark = pytest.mark.action_surface_acceptance


def _raise_cash_buffer(conn, amount: float) -> None:
    state = read_state(conn)
    assert state is not None
    profile = deepcopy(state.company_profile)
    profile.setdefault("params", {})["finance.min_cash_buffer"] = amount
    write_state(conn, company_profile=profile)


def test_completed_day_replay_restores_a_facility_draw_before_redrawing(tmp_path):
    conn = init_db(tmp_path / "facility-draw-replay.duckdb")
    opening = seed_fixture_world(conn, START)
    _raise_cash_buffer(conn, 12_000_000.0)
    financing.commit_facility(
        conn,
        financing.CommitFacility(
            command_id="NEG-REPLAY-DRAW",
            sim_date=opening,
            decision_id="DEC-REPLAY-DRAW",
            approved=True,
            requested_amount=5_000_000.0,
            facility_id="FAC-DM-REPLAY",
            facility_type="term_loan",
            lender="Anchor Commercial Bank",
            principal=5_000_000.0,
            interest_rate=0.115,
            term_months=36,
            actor_id="anchor_commercial_bank",
            covenants="Availability against the borrowing base.",
        ),
    )

    run_tick(conn, 1, run_sanity=False)
    expected = conn.execute(
        "SELECT drawn_amount, outstanding_balance FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-DM-REPLAY'"
    ).fetchone()
    assert expected[0] > 0, "the raised buffer should have forced a draw"

    write_state(conn, sim_date=opening)
    run_tick(conn, 1, run_sanity=False)

    assert conn.execute(
        "SELECT drawn_amount, outstanding_balance FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-DM-REPLAY'"
    ).fetchone() == expected, "a replayed draw must not stack on the first one"
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries WHERE sim_date = ? "
        "AND ref_type = 'debt_facility_draw'",
        [START],
    ).fetchone()[0] == 2
    conn.close()


def test_completed_day_replay_repays_scheduled_principal_exactly_once(tmp_path):
    """Replaying a payment date must not amortize the facility twice."""
    conn = init_db(tmp_path / "amortization-replay.duckdb")
    month_start = date(2026, 4, 1)
    seed_fixture_world(conn, month_start)
    run_tick(conn, 1, run_sanity=False)

    expected = conn.execute(
        "SELECT outstanding_balance FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-TERM-01'"
    ).fetchone()
    assert float(expected[0]) < 4_500_000.0, "the payment date should have billed"

    write_state(conn, sim_date=month_start - timedelta(days=1))
    run_tick(conn, 1, run_sanity=False)

    assert conn.execute(
        "SELECT outstanding_balance FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-TERM-01'"
    ).fetchone() == expected
    conn.close()


def test_completed_day_replay_pays_an_authorized_prepayment_exactly_once(tmp_path):
    """A replayed Finance decision reauthorizes; the cash still only leaves once."""
    monday = date(2026, 3, 2)
    conn = init_db(tmp_path / "prepayment-replay.duckdb")
    opening = seed_fixture_world(conn, monday)

    def authorize(connection, sim_date):
        financing.authorize_prepayment(
            connection,
            financing.AuthorizePrepayment(
                command_id="REPLAY-001",
                sim_date=sim_date,
                decision_id="DEC-REPLAY-PREPAY",
                facility_id="FAC-TERM-01",
                amount=300_000.0,
                actor_id="finance",
            ),
        )

    run_tick(conn, 1, run_sanity=False, on_weekly_agents=authorize)
    expected = conn.execute(
        "SELECT outstanding_balance FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-TERM-01'"
    ).fetchone()
    assert float(expected[0]) == pytest.approx(4_200_000.0)

    write_state(conn, sim_date=opening)
    run_tick(conn, 1, run_sanity=False, on_weekly_agents=authorize)

    assert conn.execute(
        "SELECT outstanding_balance FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-TERM-01'"
    ).fetchone() == expected
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_prepayment' AND account_code = '1000'"
    ).fetchone()[0] == 1
    conn.close()


def test_completed_day_replay_restores_revolver_before_redrawing(tmp_path):
    conn = init_db(tmp_path / "revolver-replay.duckdb")
    opening = seed_fixture_world(conn, START)
    _raise_cash_buffer(conn, 5_000_000.0)
    before = conn.execute(
        """
        SELECT drawn_amount, outstanding_balance, status
        FROM finance.debt_facilities WHERE facility_id = 'FAC-REV-01'
        """
    ).fetchone()

    run_tick(conn, 1, run_sanity=False)
    expected = conn.execute(
        """
        SELECT drawn_amount, outstanding_balance, status
        FROM finance.debt_facilities WHERE facility_id = 'FAC-REV-01'
        """
    ).fetchone()
    assert expected[1] > before[1]

    write_state(conn, sim_date=opening)
    run_tick(conn, 1, run_sanity=False)

    assert conn.execute(
        """
        SELECT drawn_amount, outstanding_balance, status
        FROM finance.debt_facilities WHERE facility_id = 'FAC-REV-01'
        """
    ).fetchone() == expected
    assert conn.execute(
        """
        SELECT count(*) FROM finance.gl_entries
        WHERE sim_date = ? AND ref_type = 'debt_facility'
          AND ref_id = 'FAC-REV-01'
        """,
        [START],
    ).fetchone()[0] == 2
    conn.close()


def test_purge_restores_hr_parent_state_then_replay_regenerates_it(tmp_path):
    conn = init_db(tmp_path / "hr-replay.duckdb")
    opening = seed_fixture_world(conn, START)
    req_id = "REQ-REPLAY-HIRE"
    conn.execute(
        """
        INSERT INTO hr.requisitions
            (req_id, sim_date, department_id, role_title, requested_date,
             requested_by, salary, justification, status, approved_date,
             approved_by, expected_start_date)
        VALUES (?, ?, 'DEPT-FINANCE', 'Staff Accountant', ?, 'ceo', 90000,
                'Replay fixture.', 'approved', ?, 'finance', ?)
        """,
        [req_id, opening, opening, opening, START],
    )
    before_department = conn.execute(
        """
        SELECT current_headcount FROM hr.departments
        WHERE department_id = 'DEPT-FINANCE'
        """
    ).fetchone()
    before_requisition = conn.execute(
        """
        SELECT status, actual_start_date FROM hr.requisitions WHERE req_id = ?
        """,
        [req_id],
    ).fetchone()

    run_tick(conn, 1, run_sanity=False)
    expected_department = conn.execute(
        """
        SELECT current_headcount FROM hr.departments
        WHERE department_id = 'DEPT-FINANCE'
        """
    ).fetchone()
    expected_requisition = conn.execute(
        """
        SELECT status, actual_start_date FROM hr.requisitions WHERE req_id = ?
        """,
        [req_id],
    ).fetchone()
    assert expected_department[0] == before_department[0] + 1
    assert expected_requisition == ("filled", START)

    write_state(conn, sim_date=opening)
    assert _purge_day(conn, START)
    assert conn.execute(
        """
        SELECT current_headcount FROM hr.departments
        WHERE department_id = 'DEPT-FINANCE'
        """
    ).fetchone() == before_department
    assert conn.execute(
        """
        SELECT status, actual_start_date FROM hr.requisitions WHERE req_id = ?
        """,
        [req_id],
    ).fetchone() == before_requisition

    run_tick(conn, 1, run_sanity=False)
    assert conn.execute(
        """
        SELECT current_headcount FROM hr.departments
        WHERE department_id = 'DEPT-FINANCE'
        """
    ).fetchone() == expected_department
    assert conn.execute(
        """
        SELECT status, actual_start_date FROM hr.requisitions WHERE req_id = ?
        """,
        [req_id],
    ).fetchone() == expected_requisition
    conn.close()


def test_replay_snapshot_surface_covers_every_in_place_engine_parent():
    assert {
        "finance.capex",
        "finance.debt_facilities",
        "hr.departments",
    } <= set(REPLAY_MUTABLE_TABLES)


def test_account_win_day_replay_restores_fingerprinted_lifecycle_tables(
    tmp_path,
):
    conn = init_db(tmp_path / "account-win-day-replay.duckdb")
    seed_fixture_world(conn, START)
    verified_tables = (
        "wholesale.account_prospects",
        "wholesale.retail_accounts",
        "wholesale.placements",
    )
    assert set(verified_tables) <= set(REPLAY_VERIFICATION_TABLES)

    def image(table: str) -> list[str]:
        return [
            str(row[0])
            for row in conn.execute(
                f"SELECT cast(to_json(source) AS VARCHAR) "
                f"FROM {table} AS source ORDER BY 1"
            ).fetchall()
        ]

    before = {table: image(table) for table in verified_tables}
    capture_before_day(conn, START)
    offer = account_prospects.OfferProspect(
        prospect_id="PRO-REPLAY-001",
        sim_date=START,
        name="Replay Specialty",
        account_type="specialty",
        doors_hint=100,
        buyer_intent="Seeking a bounded replay pilot.",
    )
    pursuit = account_prospects.PursueProspect(
        prospect_id=offer.prospect_id,
        sim_date=START,
        decision_id="DEC-REPLAY-SALES",
        starter_skus=("SKU-0101", "SKU-0102"),
        doors_asked=100,
    )
    outcome = NewAccountOutcome(
        prospect_id=offer.prospect_id,
        outcome="won",
        skus=["SKU-0101"],
        doors_awarded=60,
        sku_door_awards=[{"sku": "SKU-0101", "doors": 60}],
        term_months=6,
    )
    assert account_prospects.offer_prospect(conn, offer).applied
    assert account_prospects.pursue_prospect(conn, pursuit).applied
    assert account_prospects.apply_account_pitch(
        conn,
        account_prospects.ApplyAccountPitch(
            prospect_id=offer.prospect_id,
            sim_date=START,
            negotiation_id="NEG-REPLAY-ACCOUNT",
            outcome=outcome,
        ),
    ).applied
    assert any(image(table) != before[table] for table in verified_tables)

    _purge_day(conn, START)

    assert {table: image(table) for table in verified_tables} == before
    conn.close()


def test_old_checkpoint_without_snapshot_table_migrates_on_capture(tmp_path):
    conn = init_db(tmp_path / "old-checkpoint.duckdb")
    opening = seed_fixture_world(conn, START)
    conn.execute("DROP TABLE sim.replay_state_snapshots")

    assert restore_before_day(conn, START) is False
    capture_before_day(conn, START)

    assert {
        row[0]
        for row in conn.execute(
            """
            SELECT DISTINCT table_name FROM sim.replay_state_snapshots
            WHERE snapshot_date = ?
            """,
            [START],
        ).fetchall()
    } == set(REPLAY_MUTABLE_TABLES)
    assert read_state(conn).sim_date == opening
    conn.close()


def test_completed_day_replay_fails_closed_without_exact_parent_snapshot(
    tmp_path,
):
    conn = init_db(tmp_path / "missing-parent-snapshot.duckdb")
    opening = seed_fixture_world(conn, START)
    run_tick(conn, 1, run_sanity=False)
    after_day = conn.execute(
        "SELECT drawn_amount, outstanding_balance, status "
        "FROM finance.debt_facilities ORDER BY facility_id"
    ).fetchall()
    conn.execute(
        "DELETE FROM sim.replay_state_snapshots WHERE snapshot_date = ?",
        [START],
    )
    write_state(conn, sim_date=opening)

    with pytest.raises(
        RuntimeError,
        match="exact pre-day parent snapshot is missing",
    ):
        run_tick(conn, 1, run_sanity=False)

    assert conn.execute(
        "SELECT drawn_amount, outstanding_balance, status "
        "FROM finance.debt_facilities ORDER BY facility_id"
    ).fetchall() == after_day
    assert read_state(conn).sim_date == opening
    conn.close()


def test_generic_day_purge_rewinds_line_review_contract_lifecycle(tmp_path):
    conn = init_db(tmp_path / "line-review-day-purge.duckdb")
    seed_fixture_world(conn, START)
    skus = [
        str(row[0])
        for row in conn.execute(
            "SELECT DISTINCT sku FROM wholesale.placements "
            "WHERE account_id = 'ACC-001' ORDER BY sku LIMIT 2"
        ).fetchall()
    ]
    prior_placements = conn.execute(
        "SELECT placement_id, start_date, end_date, status "
        "FROM wholesale.placements WHERE account_id = 'ACC-001' "
        "ORDER BY placement_id"
    ).fetchall()
    prior_account = conn.execute(
        "SELECT contract_start_date, contract_end_date, "
        "fill_rate_requirement, chargeback_rate "
        "FROM wholesale.retail_accounts WHERE account_id = 'ACC-001'"
    ).fetchone()
    capture_before_day(conn, START)
    command = line_review.ApplyLineReview(
        sim_date=START,
        account_id="ACC-001",
        causation_id="NEG-REPLAY-LINE-REVIEW",
        outcome=LineReviewOutcome(
            account_id="ACC-001",
            outcome="reduced",
            skus_awarded=skus,
            doors_awarded=2,
            sku_door_awards=[
                {"sku": skus[0], "doors": 1},
                {"sku": skus[1], "doors": 1},
            ],
            fill_rate_requirement=0.97,
            chargeback_rate=0.04,
            term_months=12,
        ),
    )
    line_review.apply_line_review(conn, command)

    _purge_day(conn, START)

    assert conn.execute(
        "SELECT placement_id, start_date, end_date, status "
        "FROM wholesale.placements WHERE account_id = 'ACC-001' "
        "ORDER BY placement_id"
    ).fetchall() == prior_placements
    assert conn.execute(
        "SELECT contract_start_date, contract_end_date, "
        "fill_rate_requirement, chargeback_rate "
        "FROM wholesale.retail_accounts WHERE account_id = 'ACC-001'"
    ).fetchone() == prior_account
    assert conn.execute(
        "SELECT count(*) FROM wholesale.line_reviews "
        "WHERE line_review_id = ?",
        [command.review_id],
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_id = ?",
        [f"EVT-{command.review_id}"],
    ).fetchone()[0] == 0
    conn.close()


def test_supplier_rewind_ignores_same_day_buy_references(tmp_path):
    conn = init_db(tmp_path / "supplier-same-day-reference-replay.duckdb")
    opening = seed_fixture_world(conn, START)
    quote_command = supplier_quote.CommitSupplierQuote(
        sim_date=opening,
        proposal_id="PROP-REPLAY-SUPPLIER",
        proposal_decision_id="DEC-REPLAY-PRODUCT",
        negotiation_id="NEG-REPLAY-SUPPLIER",
        quote=SupplierQuote(
            supplier_id="SUP-REPLAY-NEW",
            sku="PROGRAM-REPLAY",
            unit_cost=18.4,
            tooling_cost=61_000,
            moq_units=3_000,
            lead_time_days=52,
            deposit_pct=0.35,
            payment_terms_days=30,
            narrative="Replay fixture.",
        ),
        proposal={
            "name": "Replay Platform",
            "category": "outdoor",
            "target_cost": 18.4,
            "target_price": 74.0,
        },
    )
    quote_id = supplier_quote.commit_supplier_quote(conn, quote_command)
    capture_before_day(conn, START)
    supplier_quote.apply_capex_authority(
        conn,
        supplier_quote.ApplyCapexAuthority(
            sim_date=START,
            decision_id="DEC-REPLAY-CEO",
            legacy_approvals=(),
            authorizations=(
                supplier_quote.CapexAuthorization(
                    quote_id=quote_id,
                    proposal_id=quote_command.proposal_id,
                    max_amount=61_000,
                ),
            ),
        ),
    )
    assert conn.execute(
        "SELECT status, materialized_sku "
        "FROM ops.supplier_quote_commitments "
        "WHERE quote_id = ?",
        [quote_id],
    ).fetchone() == ("developing", None)
    _product_id, sku, _capex_id = (
        supplier_quote.materialize_developed_quote(
            conn,
            sim_date=START,
            quote_id=quote_id,
        )
    )
    conn.execute(
        "UPDATE ops.product_development_queue "
        "SET status = 'completed', completed_date = ?, "
        "last_updated_date = ?, materialized_sku = ? "
        "WHERE source_id = ?",
        [START, START, sku, quote_id],
    )
    conn.execute(
        "INSERT INTO ops.po_requests "
        "(po_request_id, sim_date, sku, qty, supplier_id, status) "
        "VALUES ('POR-REPLAY-SAME-DAY', ?, ?, 10, 'SUP-REPLAY-NEW', "
        "'pending')",
        [START, sku],
    )

    _purge_day(conn, START)

    assert conn.execute(
        "SELECT count(*) FROM ops.po_requests "
        "WHERE po_request_id = 'POR-REPLAY-SAME-DAY'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM catalog.suppliers "
        "WHERE supplier_id = 'SUP-REPLAY-NEW'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT status, reason_code, product_id, materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone() == (
        "pending",
        "awaiting_capex_authority",
        None,
        None,
        None,
    )
    conn.close()


def test_specialized_rewind_restores_support_churn_and_po_cancellation(tmp_path):
    conn = init_db(tmp_path / "specialized-parent-replay.duckdb")
    opening = seed_fixture_world(conn, START)
    old_day = opening - timedelta(days=5)
    conn.execute(
        """
        INSERT INTO cx.support_tickets
            (ticket_id, sim_date, opened_date, resolved_date, resolution_hours,
             status)
        VALUES ('TKT-BACKLOG', ?, ?, ?, 72, 'resolved')
        """,
        [old_day, old_day, START],
    )
    customer_id = "CUST-CHURN-REPLAY"
    conn.execute(
        """
        INSERT INTO dtc.customers
            (customer_id, first_order_date, lifetime_orders, lifetime_revenue,
             repeat_propensity, is_churned, churn_date, last_order_date)
        VALUES (?, ?, 1, 50, 0.2, true, ?, ?)
        """,
        [customer_id, old_day, START, old_day],
    )
    conn.execute(
        """
        UPDATE dtc.customers SET is_churned = true, churn_date = ?
        WHERE customer_id = ?
        """,
        [START, customer_id],
    )
    conn.execute(
        """
        INSERT INTO ops.purchase_orders
            (po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost,
             order_date, status)
        VALUES ('PO-CANCELLED', ?, 'SUP-001', 'SKU-0101', 10, 12, 120, ?,
                'cancelled')
        """,
        [old_day, old_day],
    )
    record_event(
        conn,
        event_id="EVT-PO-CANCELLED",
        sim_date=START,
        workflow="procure_to_pay",
        event_type="purchase_order_cancelled",
        actor_type="agent",
        actor_id="supply_chain",
        causation_type="agent_decision",
        causation_id="DEC-CANCEL",
        correlation_id="PO-CANCELLED",
        document_type="purchase_order",
        document_id="PO-CANCELLED",
        from_status="in_production",
        to_status="cancelled",
        outcome="accepted",
        reason_code="applied",
        detail={"fingerprint": "cancelled-fixture"},
    )

    _purge_day(conn, START)

    assert conn.execute(
        """
        SELECT status, resolved_date, resolution_hours
        FROM cx.support_tickets WHERE ticket_id = 'TKT-BACKLOG'
        """
    ).fetchone() == ("open", None, None)
    assert conn.execute(
        """
        SELECT is_churned, churn_date FROM dtc.customers WHERE customer_id = ?
        """,
        [customer_id],
    ).fetchone() == (False, None)
    assert conn.execute(
        """
        SELECT status FROM ops.purchase_orders WHERE po_id = 'PO-CANCELLED'
        """
    ).fetchone()[0] == "in_production"
    conn.close()
