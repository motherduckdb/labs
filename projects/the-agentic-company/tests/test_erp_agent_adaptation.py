"""Decision-value tests for ERP feedback.

The audit row is not the feature. The feature is that a responsible agent sees
the observable outcome and makes a materially different next decision. These
tests run real repeated weekly turns with offline backends. Supply Chain reacts
to a Finance denial, and Warehouse reacts to an O2C promise exception created
by the intervening daily physics. The decisions then change real documents and
throughput rather than stopping at a briefing assertion.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world
from test_agents import _make_skus_short

from agentic_company.agents import supply_purchasing
from agentic_company.agents.base import AgentRunner, LLMResponse
from agentic_company.agents.departments import run_weekly_agents
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine import replenishment
from agentic_company.erp.audit import record_event
from agentic_company.simulation import run_tick


START_DATE = date(2026, 3, 2)
DENIED_REQUEST_ID = "POR-20260302-000"

pytestmark = pytest.mark.action_surface_acceptance


class AdaptiveBackend:
    """Deterministic backend whose Supply Chain policy reads ERP feedback."""

    def __init__(self) -> None:
        self.supply_briefings: list[str] = []

    def complete(self, *, model, messages, response_format, max_tokens):
        del max_tokens
        briefing = next(
            message["content"]
            for message in reversed(messages)
            if message["role"] == "user"
        )
        schema_name = response_format["json_schema"]["name"]

        if schema_name == "SupplyPlan":
            self.supply_briefings.append(briefing)
            prior_finance_denial = (
                DENIED_REQUEST_ID in briefing
                and "denied_by_finance" in briefing
                and "## Recently denied by Finance" in briefing
            )
            payload = {
                "purchase_orders": [
                    {
                        "sku": "SKU-0101",
                        "qty": 5_000 if prior_finance_denial else 20_000,
                        "supplier_id": "SUP-001",
                        "freight": "ocean" if prior_finance_denial else "air",
                        "needed_by": None,
                    }
                ],
                "reorder_point_updates": [],
                "liquidation_proposals": [],
                "rationale": (
                    "Finance denied the cash-heavy expedite, so reduce the "
                    "commitment and use ocean."
                    if prior_finance_denial
                    else "Use air for the initial replenishment request."
                ),
                "memo_summary": (
                    "Reworked the denied buy to 5,000 units by ocean."
                    if prior_finance_denial
                    else "Requested 20,000 units by air."
                ),
            }
        elif schema_name == "FinancePlan":
            pending_section = briefing.split(
                "## Exceptions awaiting your ruling", maxsplit=1
            )[-1].split("## Headcount requisitions", maxsplit=1)[0]
            payload = {
                "inventory_otb": None,
                "approved_po_ids": [],
                "denied_po_ids": (
                    [DENIED_REQUEST_ID]
                    if DENIED_REQUEST_ID in pending_section
                    else []
                ),
                "approved_req_ids": [],
                "denied_req_ids": [],
                "loan_request": None,
                "cash_notes": "The expedite would breach our cash discipline.",
                "rationale": "Preserve liquidity by denying the air-freight exception.",
                "memo_summary": "Denied the cash-heavy expedite.",
            }
        elif schema_name == "MarketingPlan":
            payload = {
                "spend_by_channel": {},
                "promos": [],
                "email_sends_per_week": 1,
                "rationale": "Hold the current plan.",
                "memo_summary": "No marketing changes.",
            }
        elif schema_name == "WarehousePlan":
            payload = {
                "shifts": 1,
                "receiving_priority": [],
                "ship_speed_target_days": 2.0,
                "escalations": [],
                "rationale": "Current capacity is adequate.",
                "memo_summary": "No warehouse changes.",
            }
        else:  # pragma: no cover - the weekly role list is the test contract
            raise AssertionError(f"unexpected schema {schema_name!r}")

        return LLMResponse(
            content=json.dumps(payload),
            model=model,
            finish_reason="stop",
        )


class WarehouseExceptionBackend(AdaptiveBackend):
    """Warehouse reacts only after physics reports a missed ship promise."""

    def __init__(self) -> None:
        super().__init__()
        self.warehouse_briefings: list[str] = []

    def complete(self, *, model, messages, response_format, max_tokens):
        schema_name = response_format["json_schema"]["name"]
        if schema_name != "WarehousePlan":
            return super().complete(
                model=model,
                messages=messages,
                response_format=response_format,
                max_tokens=max_tokens,
            )

        briefing = next(
            message["content"]
            for message in reversed(messages)
            if message["role"] == "user"
        )
        self.warehouse_briefings.append(briefing)
        observed_missed_promise = (
            "## Recent fulfillment exceptions" in briefing
            and "shipment_promise_missed" in briefing
            and "promise_missed" in briefing
            and "WO-WAREHOUSE-BACKLOG" in briefing
        )
        shifts = 2 if observed_missed_promise else 1
        return LLMResponse(
            content=json.dumps(
                {
                    "shifts": shifts,
                    "receiving_priority": [],
                    "ship_speed_target_days": 2.0,
                    "escalations": [],
                    "rationale": (
                        "The executable wholesale backlog exceeds one-shift "
                        "throughput, so add a second shift."
                        if shifts == 2
                        else "Hold one shift."
                    ),
                    "memo_summary": (
                        "Added a second shift to clear reserved wholesale demand."
                        if shifts == 2
                        else "Held one warehouse shift."
                    ),
                }
            ),
            model=model,
            finish_reason="stop",
        )


def _supply_payload(conn, sim_date: date) -> dict:
    row = conn.execute(
        "SELECT payload FROM ground_truth.decisions "
        "WHERE sim_date = ? AND agent_role = 'supply_chain'",
        [sim_date],
    ).fetchone()
    assert row is not None
    return json.loads(row[0])


def test_finance_denial_changes_supply_chains_next_quantity_and_freight_mode(
    tmp_path,
):
    conn = init_db(tmp_path / "erp-agent-adaptation.duckdb")
    seed_fixture_world(conn, START_DATE)
    # The fixture world opens SKU-0101 well above its order-up-to target and,
    # on the very first simulated day, has no trailing sales history at all —
    # so its order-up-to target, and therefore its headroom, is exactly zero.
    # The position clamp in supply_purchasing.clamp_qty then cuts the requested
    # 20,000-unit air buy down to a single MOQ lot, too small to trip the
    # air-expedite threshold and reach Finance at all. Make the SKU genuinely
    # short, and give it enough trailing demand that the shortage is worth the
    # whole ask, so the request that reaches Finance is the one under test.
    _make_skus_short(conn, "SKU-0101")
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        "unit_price) VALUES ('WITEM-SKU0101-DEMAND-HISTORY', "
        "'WO-SKU0101-DEMAND-HISTORY', ?, 'SKU-0101', 3_000, 20)",
        [START_DATE - timedelta(days=7)],
    )
    # Pinned here rather than left implicit: if the clamp ever cuts this ask the
    # test would still pass its Finance assertions against a different request.
    assert supply_purchasing.clamp_qty(
        20_000,
        2_000,
        replenishment.buy_headroom_units(conn, START_DATE)["SKU-0101"],
    ) == 20_000
    backend = AdaptiveBackend()
    settings = Settings()
    runner = AgentRunner(settings, backend=backend)

    first = run_weekly_agents(conn, settings, START_DATE, runner)
    assert first.failed == []
    assert conn.execute(
        "SELECT status FROM ops.po_requests WHERE po_request_id = ?",
        [DENIED_REQUEST_ID],
    ).fetchone() == ("denied",)
    assert conn.execute(
        "SELECT reason_code FROM workflow.events "
        "WHERE workflow = 'procure_to_pay' "
        "AND event_type = 'deny_purchase_request' "
        "AND document_id = ?",
        [DENIED_REQUEST_ID],
    ).fetchone() == ("denied_by_finance",)

    schedule_day = START_DATE + timedelta(days=1)
    record_event(
        conn,
        event_id="EVT-P2P-SCHEDULE-PO-DELAYED-20260303",
        sim_date=schedule_day,
        workflow="procure_to_pay",
        event_type="supplier_schedule_changed",
        actor_type="counterparty",
        actor_id="SUP-001",
        causation_type="physical_event",
        causation_id="supplier_schedule:SUP-001:2026-03-03",
        correlation_id="PO-DELAYED",
        document_type="purchase_order",
        document_id="PO-DELAYED",
        from_status="in_production",
        to_status="in_production",
        outcome="accepted",
        reason_code="supplier_delay",
        detail={
            "prior_ship_date": date(2026, 3, 20),
            "new_ship_date": date(2026, 3, 27),
            "prior_arrival_date": date(2026, 4, 20),
            "new_arrival_date": date(2026, 4, 27),
            "private_reasoning": "PRIVATE-SUPPLIER-CAPACITY-SIGNAL",
        },
    )
    schedule_detail = conn.execute(
        "SELECT detail FROM workflow.events "
        "WHERE event_id = 'EVT-P2P-SCHEDULE-PO-DELAYED-20260303'"
    ).fetchone()[0]
    assert json.loads(schedule_detail) == {
        "new_arrival_date": "2026-04-27",
        "new_ship_date": "2026-03-27",
        "prior_arrival_date": "2026-04-20",
        "prior_ship_date": "2026-03-20",
    }

    next_week = START_DATE + timedelta(days=7)
    second = run_weekly_agents(conn, settings, next_week, runner)
    assert second.failed == []

    first_order = _supply_payload(conn, START_DATE)["purchase_orders"][0]
    next_order = _supply_payload(conn, next_week)["purchase_orders"][0]
    conn.close()

    assert (first_order["qty"], first_order["freight"]) == (20_000, "air")
    assert (next_order["qty"], next_order["freight"]) == (5_000, "ocean")
    assert DENIED_REQUEST_ID in backend.supply_briefings[-1]
    assert "denied_by_finance" in backend.supply_briefings[-1]
    assert "supplier_schedule_changed" in backend.supply_briefings[-1]
    assert "supplier_delay" in backend.supply_briefings[-1]
    assert "PRIVATE-SUPPLIER-CAPACITY-SIGNAL" not in backend.supply_briefings[-1]


def _run_warehouse_exception_world(path) -> dict:
    conn = init_db(path)
    opening = seed_fixture_world(conn, START_DATE)
    order_date = opening - timedelta(days=8)
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 60 "
        "WHERE department_id = 'DEPT-WAREHOUSE'"
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, "
        "qty_shipped, unit_price, order_date, requested_ship_date, status, "
        "acceptance_fingerprint) "
        "VALUES ('WO-WAREHOUSE-BACKLOG', ?, 'ACC-001', 'SKU-0101', "
        "30000, 0, 20, ?, ?, 'pending', 'warehouse-backlog-fixture')",
        [order_date, order_date, order_date],
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        "unit_price) VALUES ('WITEM-WAREHOUSE-BACKLOG', "
        "'WO-WAREHOUSE-BACKLOG', ?, 'SKU-0101', 30000, 20)",
        [order_date],
    )
    conn.execute(
        "INSERT INTO ops.order_allocations "
        "(allocation_id, sim_date, channel, order_id, order_line_id, sku, "
        "location_id, qty, status, reserved_date, priority_rank, "
        "causation_type, causation_id, correlation_id) "
        "VALUES ('ALLOC-WAREHOUSE-BACKLOG', ?, 'wholesale', "
        "'WO-WAREHOUSE-BACKLOG', 'WITEM-WAREHOUSE-BACKLOG', 'SKU-0101', "
        "'MAIN', 30000, 'reserved', ?, 1, 'retailer_order', "
        "'WO-WAREHOUSE-BACKLOG', 'WO-WAREHOUSE-BACKLOG')",
        [order_date, order_date],
    )

    settings = Settings()
    backend = WarehouseExceptionBackend()
    runner = AgentRunner(settings, backend=backend)

    def weekly(c, sim_date):
        result = run_weekly_agents(c, settings, sim_date, runner)
        assert result.failed == []

    run_tick(
        conn,
        8,
        on_weekly_agents=weekly,
        run_sanity=False,
        echo_sanity=False,
    )
    next_week = START_DATE + timedelta(days=7)
    decisions = [
        (sim_date, json.loads(payload))
        for sim_date, payload in conn.execute(
            "SELECT sim_date, payload FROM ground_truth.decisions "
            "WHERE agent_role = 'warehouse' ORDER BY sim_date"
        ).fetchall()
    ]
    shifts = conn.execute(
        "SELECT shifts, units_ship_capacity, units_shipped_actual "
        "FROM ops.warehouse_shifts WHERE sim_date IN (?, ?) ORDER BY sim_date",
        [START_DATE, next_week],
    ).fetchall()
    backlog_shipped = [
        row[1]
        for row in conn.execute(
            "SELECT sim_date, coalesce(sum(qty), 0) "
            "FROM ops.outbound_shipments "
            "WHERE sim_date IN (?, ?) AND order_id = 'WO-WAREHOUSE-BACKLOG' "
            "GROUP BY sim_date ORDER BY sim_date",
            [START_DATE, next_week],
        ).fetchall()
    ]
    exceptions = conn.execute(
        "SELECT sim_date, event_type, reason_code, document_type, document_id "
        "FROM workflow.events WHERE workflow = 'order_to_cash' "
        "AND correlation_id = 'WO-WAREHOUSE-BACKLOG' "
        "AND event_type = 'shipment_promise_missed' ORDER BY sim_date, event_id"
    ).fetchall()
    conn.close()
    return {
        "briefings": backend.warehouse_briefings,
        "decisions": decisions,
        "shifts": shifts,
        "backlog_shipped": backlog_shipped,
        "exceptions": exceptions,
    }


def test_warehouse_agent_changes_next_turn_after_real_o2c_exception(tmp_path):
    result = _run_warehouse_exception_world(
        tmp_path / "warehouse-multi-turn.duckdb"
    )

    first_briefing, next_briefing = result["briefings"]
    assert "WO-WAREHOUSE-BACKLOG" in first_briefing
    assert "## Recent fulfillment exceptions" not in first_briefing
    assert "shipment_promise_missed" in next_briefing
    assert "promise_missed" in next_briefing
    assert "WO-WAREHOUSE-BACKLOG" in next_briefing

    assert [row[0] for row in result["decisions"]] == [
        START_DATE,
        START_DATE + timedelta(days=7),
    ]
    assert [row[1]["shifts"] for row in result["decisions"]] == [1, 2]
    assert [row[0] for row in result["shifts"]] == [1, 2]
    assert result["shifts"][1][1] > result["shifts"][0][1]
    assert result["shifts"][1][2] > result["shifts"][0][2]
    assert result["backlog_shipped"][1] > result["backlog_shipped"][0]

    assert result["exceptions"]
    assert result["exceptions"][0][0] == START_DATE
    assert result["exceptions"][0][1:4] == (
        "shipment_promise_missed",
        "promise_missed",
        "outbound_shipment",
    )
