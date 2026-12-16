from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import duckdb
import pytest

from agentic_company.db.migrate import init_db
from agentic_company.engine.sanity import _check_orphan_references
from agentic_company.erp.audit import record_event
from agentic_company.publish import publish
from agentic_company.state import init_state

SIM_DATE = date(2027, 1, 15)
RUN_ID = "RUN-ERP-AUDIT"
pytestmark = pytest.mark.action_surface_acceptance


@pytest.fixture
def conn(tmp_path):
    connection = init_db(tmp_path / "source.duckdb")
    init_state(connection, SIM_DATE, seed=42, run_id=RUN_ID)
    yield connection
    connection.close()


def event_args(**overrides):
    values = {
        "event_id": "EVT-P2P-0001",
        "sim_date": SIM_DATE,
        "workflow": "procure_to_pay",
        "event_type": "purchase_request_approved",
        "actor_type": "agent",
        "actor_id": "finance",
        "causation_type": "command",
        "causation_id": "CMD-P2P-0001",
        "correlation_id": "P2P-0001",
        "document_type": "purchase_request",
        "document_id": "PR-0001",
        "from_status": "pending",
        "to_status": "approved",
        "outcome": "accepted",
        "reason_code": None,
        "detail": {"approved_qty": 800},
    }
    values.update(overrides)
    return values


def test_sanity_reports_erp_child_documents_without_their_parent(conn):
    conn.execute(
        "INSERT INTO finance.ap_payments "
        "(payment_id, sim_date, bill_id, payment_date, amount, status) "
        "VALUES ('PAY-ORPHAN', ?, 'BILL-MISSING', ?, 10, 'posted')",
        [SIM_DATE, SIM_DATE],
    )

    findings = _check_orphan_references(conn, SIM_DATE, SIM_DATE)

    assert any(
        "ap_payments -> ap_bills" in finding.message for finding in findings
    )


def test_record_event_derives_timeline_run_id(conn):
    assert record_event(conn, **event_args()) is True

    row = conn.execute(
        "SELECT event_id, run_id, sim_date, workflow, document_id "
        "FROM workflow.events"
    ).fetchone()
    assert row == ("EVT-P2P-0001", RUN_ID, SIM_DATE, "procure_to_pay", "PR-0001")


def test_record_event_requires_an_initialized_timeline(tmp_path):
    connection = init_db(tmp_path / "empty.duckdb")
    try:
        with pytest.raises(RuntimeError, match="timeline run_id"):
            record_event(connection, **event_args())
    finally:
        connection.close()


def test_exact_replay_is_idempotent_without_overwriting(conn):
    assert record_event(conn, **event_args()) is True
    created_at = conn.execute(
        "SELECT created_at FROM workflow.events WHERE event_id = 'EVT-P2P-0001'"
    ).fetchone()[0]

    assert record_event(conn, **event_args()) is False

    row = conn.execute(
        "SELECT count(*), min(created_at), max(created_at) FROM workflow.events "
        "WHERE event_id = 'EVT-P2P-0001'"
    ).fetchone()
    assert row == (1, created_at, created_at)


def test_event_id_collision_with_different_payload_fails_closed(conn):
    assert record_event(conn, **event_args()) is True

    with pytest.raises(ValueError, match="ID collision"):
        record_event(conn, **event_args(outcome="rejected", reason_code="insufficient_authority"))

    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events WHERE event_id = 'EVT-P2P-0001'"
    ).fetchone() == ("accepted", None)


def test_detail_is_json_safe_deterministic_and_strips_private_fields(conn):
    record_event(
        conn,
        **event_args(
            detail={
                "amount": Decimal("1234.50"),
                "needed_by": date(2027, 3, 1),
                "qty": 800,
                "private_reasoning": "SECRET-A",
                "po_id": {
                    "sku": "SKU-0101",
                    "rationale": "SECRET-B",
                    "container_id": {
                        "ground_truth": {"hidden": "SECRET-C"},
                    },
                },
            }
        ),
    )

    stored = conn.execute(
        "SELECT detail FROM workflow.events WHERE event_id = 'EVT-P2P-0001'"
    ).fetchone()[0]
    assert json.loads(stored) == {
        "amount": "1234.50",
        "needed_by": "2027-03-01",
        "po_id": {"container_id": {}, "sku": "SKU-0101"},
        "qty": 800,
    }
    assert "SECRET" not in stored


@pytest.mark.parametrize(
    "detail",
    [{"amount": float("nan")}, {"amount": object()}, ["not-a-map"]],
)
def test_detail_rejects_values_that_cannot_be_safe_deterministic_json(conn, detail):
    with pytest.raises((TypeError, ValueError)):
        record_event(conn, **event_args(detail=detail))
    assert conn.execute("SELECT count(*) FROM workflow.events").fetchone()[0] == 0


@pytest.mark.parametrize(
    "detail",
    [
        {"reservation_price": 12.50},
        {"internal_reasoning": "choose the hidden option"},
        {"po_id": {"internal_reasoning": "nested hidden option"}},
    ],
)
def test_novel_detail_keys_fail_closed_at_any_depth(conn, detail):
    with pytest.raises(ValueError, match="not an approved public detail field"):
        record_event(conn, **event_args(detail=detail))
    assert conn.execute("SELECT count(*) FROM workflow.events").fetchone()[0] == 0


def test_private_detail_changes_do_not_change_the_public_replay_identity(conn):
    first = event_args(
        detail={
            "qty": 800,
            "private_reasoning": "hidden first draft",
            "po_id": {
                "sku": "SKU-0101",
                "ground_truth": {"reservation_price": 10},
            },
        }
    )
    assert record_event(conn, **first) is True

    replay = event_args(
        detail={
            "po_id": {
                "ground_truth": {"reservation_price": 99},
                "sku": "SKU-0101",
            },
            "private_reasoning": "hidden revised draft",
            "qty": 800,
        }
    )
    assert record_event(conn, **replay) is False
    assert conn.execute(
        "SELECT detail FROM workflow.events WHERE event_id = 'EVT-P2P-0001'"
    ).fetchone()[0] == '{"po_id":{"sku":"SKU-0101"},"qty":800}'

    with pytest.raises(ValueError, match="ID collision"):
        record_event(conn, **event_args(detail={"qty": 801, "po_id": {"sku": "SKU-0101"}}))


def test_o2c_detail_publishes_only_its_owned_public_vocabulary(conn):
    detail = {
        "fingerprint": "O2C-FINGERPRINT-001",
        "channel": "wholesale",
        "sku": "SKU-0101",
        "requested_qty": 100,
        "available_qty": 60,
        "allocated_qty": 60,
        "shortfall_qty": 40,
        "requested_ship_date": SIM_DATE,
        "days_late": 2,
        "allocation_id": "ALLOC-0001",
        "shipment_id": "SHIP-0001",
        "invoice_id": "INV-0001",
        "order_id": {
            "sku": "SKU-0101",
            "private_reasoning": "O2C-SECRET-NESTED",
        },
        "private_notes": "O2C-SECRET-TOP",
    }
    assert record_event(
        conn,
        **event_args(
            event_id="EVT-O2C-0001",
            workflow="order_to_cash",
            event_type="allocation_shortfall",
            document_type="allocation",
            document_id="ALLOC-0001",
            outcome="rejected",
            reason_code="insufficient_inventory",
            detail=detail,
        ),
    ) is True

    stored = conn.execute(
        "SELECT detail FROM workflow.events WHERE event_id = 'EVT-O2C-0001'"
    ).fetchone()[0]
    assert json.loads(stored) == {
        "allocated_qty": 60,
        "allocation_id": "ALLOC-0001",
        "available_qty": 60,
        "channel": "wholesale",
        "days_late": 2,
        "fingerprint": "O2C-FINGERPRINT-001",
        "invoice_id": "INV-0001",
        "order_id": {"sku": "SKU-0101"},
        "requested_qty": 100,
        "requested_ship_date": SIM_DATE.isoformat(),
        "shipment_id": "SHIP-0001",
        "shortfall_qty": 40,
        "sku": "SKU-0101",
    }
    assert "O2C-SECRET" not in stored


def test_product_lifecycle_detail_has_a_narrow_public_vocabulary(conn):
    assert record_event(
        conn,
        **event_args(
            event_id="EVT-PRODUCT-LIFECYCLE-0001",
            workflow="product_lifecycle",
            event_type="launch_ruling",
            actor_id="ceo",
            causation_id="DEC-20270115-ceo",
            correlation_id="DEC-20270115-ceo",
            document_type="launch_proposal_ruling",
            document_id="LAUNCH-RULING-20270115-APPROVAL-0001",
            detail={
                "requested_name": "Audit Blue",
                "proposal_name": "Audit Blue",
                "product_id": "PRD-001",
                "sku": "SKU-0999",
                "private_reasoning": "do not publish",
            },
        ),
    ) is True

    stored = conn.execute(
        "SELECT detail FROM workflow.events "
        "WHERE event_id = 'EVT-PRODUCT-LIFECYCLE-0001'"
    ).fetchone()[0]
    assert json.loads(stored) == {
        "product_id": "PRD-001",
        "proposal_name": "Audit Blue",
        "requested_name": "Audit Blue",
        "sku": "SKU-0999",
    }
    with pytest.raises(ValueError, match="not an approved public detail field"):
        record_event(
            conn,
            **event_args(
                event_id="EVT-PRODUCT-LIFECYCLE-0002",
                workflow="product_lifecycle",
                event_type="sku_discontinuation",
                actor_id="product",
                causation_id="DEC-20270115-product",
                correlation_id="DEC-20270115-product",
                document_type="sku_discontinuation",
                document_id="SKU-DISCONTINUE-20270115-0001",
                detail={"sku": "SKU-0101", "arbitrary_state": "not public"},
            ),
        )


@pytest.mark.parametrize(
    "detail",
    [
        {"reservation_price": 12.50},
        {"internal_reasoning": "hidden option"},
        {"order_id": {"internal_reasoning": "nested hidden option"}},
    ],
)
def test_o2c_novel_detail_keys_fail_closed_at_any_depth(conn, detail):
    with pytest.raises(ValueError, match="not an approved public detail field"):
        record_event(
            conn,
            **event_args(
                event_id="EVT-O2C-0002",
                workflow="order_to_cash",
                event_type="allocation_shortfall",
                document_type="allocation",
                document_id="ALLOC-0002",
                outcome="rejected",
                reason_code="insufficient_inventory",
                detail=detail,
            ),
        )
    assert conn.execute("SELECT count(*) FROM workflow.events").fetchone()[0] == 0


def test_o2c_private_changes_do_not_change_public_replay_identity(conn):
    common = {
        "event_id": "EVT-O2C-0003",
        "workflow": "order_to_cash",
        "event_type": "shipment_promise_missed",
        "document_type": "outbound_shipment",
        "document_id": "SHIP-0003",
        "outcome": "delayed",
        "reason_code": "promise_missed",
    }
    first = event_args(
        **common,
        detail={
            "shipment_id": "SHIP-0003",
            "days_late": 2,
            "private_reasoning": "first hidden draft",
        },
    )
    assert record_event(conn, **first) is True

    replay = event_args(
        **common,
        detail={
            "private_reasoning": "revised hidden draft",
            "days_late": 2,
            "shipment_id": "SHIP-0003",
        },
    )
    assert record_event(conn, **replay) is False

    with pytest.raises(ValueError, match="ID collision"):
        record_event(
            conn,
            **event_args(
                **common,
                detail={"shipment_id": "SHIP-0003", "days_late": 3},
            ),
        )


def test_sanitized_workflow_events_publish_without_private_control_plane(tmp_path, conn):
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale) "
        "VALUES ('DEC-PRIVATE', ?, 'finance', 'finance_plan', ?, ?)",
        [SIM_DATE, json.dumps({"secret": "GROUND-TRUTH-SECRET"}), "PRIVATE-RATIONALE"],
    )
    record_event(
        conn,
        **event_args(
            detail={
                "approved_qty": 800,
                "private_notes": "PRIVATE-DETAIL-SECRET",
                "ground_truth": {"decision_id": "DEC-PRIVATE"},
            }
        ),
    )

    target_path = str(tmp_path / "target.duckdb")
    report = publish(conn, target_path)
    workflow_report = next(
        item for item in report.tables if (item.schema, item.table) == ("workflow", "events")
    )
    assert workflow_report.mode == "incremental"
    assert workflow_report.rows_published == 1

    target = duckdb.connect(target_path, read_only=True)
    try:
        assert target.execute("SELECT run_id, detail FROM workflow.events").fetchone() == (
            RUN_ID,
            '{"approved_qty":800}',
        )
        schemas = {
            row[0]
            for row in target.execute(
                "SELECT DISTINCT schema_name FROM duckdb_tables()"
            ).fetchall()
        }
        public_text = " ".join(
            str(row)
            for row in target.execute("SELECT * FROM workflow.events").fetchall()
        )
    finally:
        target.close()

    assert "ground_truth" not in schemas
    assert "sim" not in schemas
    assert "SECRET" not in public_text
    assert "PRIVATE-RATIONALE" not in public_text


@pytest.mark.parametrize("mode", ["incremental", "since", "full"])
def test_publish_revalidates_direct_event_detail_before_it_crosses_boundary(
    tmp_path, conn, mode
):
    record_event(conn, **event_args())
    target_path = str(tmp_path / f"target-{mode}.duckdb")
    publish(conn, target_path)

    direct_date = date(2027, 1, 16)
    conn.execute(
        "INSERT INTO workflow.events "
        "(event_id, run_id, sim_date, workflow, event_type, actor_type, actor_id, "
        "causation_type, causation_id, correlation_id, document_type, document_id, "
        "from_status, to_status, outcome, reason_code, detail) "
        "VALUES ('EVT-P2P-DIRECT', ?, ?, 'procure_to_pay', 'purchase_requested', "
        "'agent', 'supply_chain', 'command', 'CMD-P2P-DIRECT', 'P2P-DIRECT', "
        "'purchase_request', 'PR-DIRECT', NULL, 'pending', 'accepted', NULL, ?)",
        [
            RUN_ID,
            direct_date,
            json.dumps(
                {
                    "qty": 12,
                    "request_id": {
                        "sku": "SKU-0101",
                        "private_reasoning": "NESTED-PRIVATE-SECRET",
                    },
                    "private_notes": "TOP-LEVEL-PRIVATE-SECRET",
                }
            ),
        ],
    )

    if mode == "full":
        report = publish(conn, target_path, full=True)
        expected_rows = 2
        expected_mode = "full_refresh"
    elif mode == "since":
        report = publish(conn, target_path, since=SIM_DATE)
        expected_rows = 1
        expected_mode = "incremental"
    else:
        report = publish(conn, target_path)
        expected_rows = 1
        expected_mode = "incremental"

    workflow_report = next(
        item for item in report.tables
        if (item.schema, item.table) == ("workflow", "events")
    )
    assert (workflow_report.mode, workflow_report.rows_published) == (
        expected_mode,
        expected_rows,
    )

    target = duckdb.connect(target_path, read_only=True)
    try:
        row = target.execute(
            "SELECT event_id, run_id, sim_date, causation_id, correlation_id, "
            "document_id, detail FROM workflow.events "
            "WHERE event_id = 'EVT-P2P-DIRECT'"
        ).fetchone()
    finally:
        target.close()
    assert row[:6] == (
        "EVT-P2P-DIRECT",
        RUN_ID,
        direct_date,
        "CMD-P2P-DIRECT",
        "P2P-DIRECT",
        "PR-DIRECT",
    )
    assert json.loads(row[6]) == {
        "qty": 12,
        "request_id": {"sku": "SKU-0101"},
    }
    assert "PRIVATE-SECRET" not in row[6]


@pytest.mark.parametrize("mode", ["incremental", "since", "full"])
def test_publish_rejects_novel_direct_event_detail_before_touching_target(
    tmp_path, conn, mode
):
    record_event(conn, **event_args())
    target_path = str(tmp_path / f"target-reject-{mode}.duckdb")
    publish(conn, target_path)

    conn.execute(
        "INSERT INTO workflow.events "
        "(event_id, run_id, sim_date, workflow, event_type, actor_type, actor_id, "
        "causation_type, causation_id, correlation_id, document_type, document_id, "
        "outcome, detail) VALUES ('EVT-P2P-MALFORMED', ?, DATE '2027-01-16', "
        "'procure_to_pay', 'purchase_requested', 'agent', 'supply_chain', "
        "'command', 'CMD-P2P-MALFORMED', 'P2P-MALFORMED', 'purchase_request', "
        "'PR-MALFORMED', 'accepted', ?)",
        [
            RUN_ID,
            json.dumps(
                {
                    "request_id": {
                        "reservation_price": 99,
                        "private_reasoning": "NESTED-PRIVATE-SECRET",
                    }
                }
            ),
        ],
    )

    with pytest.raises(ValueError, match="not an approved public detail field"):
        if mode == "full":
            publish(conn, target_path, full=True)
        elif mode == "since":
            publish(conn, target_path, since=SIM_DATE)
        else:
            publish(conn, target_path)

    target = duckdb.connect(target_path, read_only=True)
    try:
        assert target.execute(
            "SELECT event_id, detail FROM workflow.events ORDER BY event_id"
        ).fetchall() == [("EVT-P2P-0001", '{"approved_qty":800}')]
    finally:
        target.close()


def test_ap_payments_are_explicit_one_to_many_bill_documents(conn):
    conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id, sim_date, vendor_type, amount, amount_paid, status) "
        "VALUES ('BILL-0001', ?, 'supplier', 1000.00, 1000.00, 'paid')",
        [SIM_DATE],
    )
    conn.executemany(
        "INSERT INTO finance.ap_payments "
        "(payment_id, sim_date, bill_id, payment_date, amount, status, causation_type, "
        " causation_id, correlation_id) VALUES (?, ?, 'BILL-0001', ?, ?, 'posted', ?, ?, ?)",
        [
            (
                "PAY-0001",
                SIM_DATE,
                SIM_DATE,
                Decimal("250.00"),
                "command",
                "CMD-PAY-0001",
                "P2P-0001",
            ),
            (
                "PAY-0002",
                SIM_DATE,
                date(2027, 1, 20),
                Decimal("750.00"),
                "schedule",
                "BILL-DUE-0001",
                "P2P-0001",
            ),
        ],
    )

    assert conn.execute(
        "SELECT count(*), sum(amount) FROM finance.ap_payments WHERE bill_id = 'BILL-0001'"
    ).fetchone() == (2, Decimal("1000.00"))


def test_ap_payment_amount_must_be_positive(conn):
    with pytest.raises(duckdb.ConstraintException):
        conn.execute(
            "INSERT INTO finance.ap_payments "
            "(payment_id, sim_date, bill_id, payment_date, amount, status) "
            "VALUES ('PAY-ZERO', ?, 'BILL-0001', ?, 0, 'posted')",
            [SIM_DATE, SIM_DATE],
        )


def test_gl_entries_have_additive_causal_provenance_columns(conn):
    columns = {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM duckdb_columns() "
            "WHERE schema_name = 'finance' AND table_name = 'gl_entries'"
        ).fetchall()
    }
    assert {"causation_type", "causation_id", "correlation_id"} <= columns


def test_schema_migration_is_idempotent_and_additive(tmp_path):
    path = tmp_path / "migration.duckdb"
    first = init_db(path)
    first.execute(
        "INSERT INTO finance.ap_payments "
        "(payment_id, sim_date, bill_id, payment_date, amount) "
        "VALUES ('PAY-KEPT', ?, 'BILL-KEPT', ?, 1.00)",
        [SIM_DATE, SIM_DATE],
    )
    first.close()

    second = init_db(path)
    try:
        assert second.execute(
            "SELECT payment_id, amount FROM finance.ap_payments"
        ).fetchone() == ("PAY-KEPT", Decimal("1.00"))
        assert second.execute(
            "SELECT count(*) FROM duckdb_tables() "
            "WHERE schema_name = 'workflow' AND table_name = 'events'"
        ).fetchone()[0] == 1
    finally:
        second.close()
