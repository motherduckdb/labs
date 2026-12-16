from __future__ import annotations

import json
from datetime import date

import pytest

from agentic_company.db.migrate import init_db
from agentic_company.engine.replay_state import capture_before_day
from agentic_company.erp import catalog, headcount
from agentic_company.simulation import _purge_day
from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def _world(tmp_path, name: str):
    conn = init_db(tmp_path / name)
    day = date(2026, 4, 6)
    seed_fixture_world(conn, day)
    return conn, day


def test_headcount_request_is_authorized_reason_coded_and_immutable(tmp_path):
    conn, day = _world(tmp_path, "headcount-request.duckdb")
    command = headcount.RequestHeadcountRequisition(
        command_id="CEO-REQUEST-001",
        sim_date=day,
        request_id="REQ-CEO-001",
        department_id="DEPT-WAREHOUSE",
        role_title="Dock planner",
        salary=75_000,
        justification="Relieve receiving congestion.",
        actor_id="ceo",
        decision_id="DEC-20260406-ceo",
    )

    applied = headcount.request_requisition(conn, command)
    replay = headcount.request_requisition(conn, command)

    assert (applied.outcome, applied.reason_code, applied.changed) == (
        "accepted",
        headcount.ReasonCode.APPLIED,
        True,
    )
    assert replay.changed is False
    assert conn.execute(
        """
        SELECT department_id, role_title, salary, requested_by, status
        FROM hr.requisitions WHERE req_id = ?
        """,
        [command.request_id],
    ).fetchone() == (
        "DEPT-WAREHOUSE",
        "Dock planner",
        pytest.approx(75_000),
        "ceo",
        "pending",
    )
    with pytest.raises(ValueError, match="collision"):
        headcount.request_requisition(
            conn,
            headcount.RequestHeadcountRequisition(
                **{**command.__dict__, "salary": 76_000}
            ),
        )

    unauthorized = headcount.request_requisition(
        conn,
        headcount.RequestHeadcountRequisition(
            **{
                **command.__dict__,
                "command_id": "PRODUCT-REQUEST-001",
                "request_id": "REQ-PRODUCT-001",
                "actor_id": "product",
            }
        ),
    )
    unknown_department = headcount.request_requisition(
        conn,
        headcount.RequestHeadcountRequisition(
            **{
                **command.__dict__,
                "command_id": "CEO-REQUEST-UNKNOWN",
                "request_id": "REQ-CEO-UNKNOWN",
                "department_id": "DEPT-NOT-REAL",
            }
        ),
    )
    assert unauthorized.reason_code is headcount.ReasonCode.INSUFFICIENT_AUTHORITY
    assert unknown_department.reason_code is headcount.ReasonCode.UNKNOWN_DEPARTMENT
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_type = ?",
        [headcount.REQUEST_EVENT_TYPE],
    ).fetchone() == (3,)
    headcount.assert_day_commit_consistent(conn, day)
    headcount.assert_consistent(conn)


def test_variant_sku_allocation_reserves_inactive_siblings_and_skips_collisions(
    tmp_path,
):
    conn, day = _world(tmp_path, "catalog-variant-allocation.duckdb")
    conn.execute(
        "UPDATE catalog.skus SET is_active = false WHERE sku = 'SKU-0104'"
    )
    conn.execute(
        """
        INSERT INTO catalog.skus
            (sku, product_id, colorway, unit_cost, list_price, is_active,
             launch_date, created_sim_date, demand_index,
             seasonality_profile, primary_supplier_id)
        SELECT 'SKU-0105', 'PRD-002', 'Reserved elsewhere', unit_cost,
               list_price, true, launch_date, created_sim_date, demand_index,
               seasonality_profile, primary_supplier_id
        FROM catalog.skus WHERE sku = 'SKU-0201'
        """
    )

    result = catalog.create_product_variant(
        conn,
        catalog.CreateProductVariant(
            command_id="CATALOG-VARIANT-NEXT-UNUSED",
            sim_date=day,
            product_id="PRD-001",
            variant_name="Cinder",
            target_price=72.0,
            actor_id="ceo",
            decision_id="DEC-20260406-ceo",
        ),
    )

    assert result.sku == "SKU-0106"
    assert conn.execute(
        "SELECT product_id FROM catalog.skus WHERE sku = ?", [result.sku]
    ).fetchone() == ("PRD-001",)
    conn.close()


def test_catalog_commands_replay_rewind_and_reject_wrong_authority(tmp_path):
    conn, day = _world(tmp_path, "catalog-commands.duckdb")
    product_id = conn.execute(
        "SELECT product_id FROM catalog.skus WHERE sku = 'SKU-0101'"
    ).fetchone()[0]
    create = catalog.CreateProductVariant(
        command_id="CATALOG-VARIANT-001",
        sim_date=day,
        product_id=product_id,
        variant_name="Cinder",
        target_price=72.0,
        actor_id="ceo",
        decision_id="DEC-20260406-ceo",
    )

    applied = catalog.create_product_variant(conn, create)
    replay = catalog.create_product_variant(conn, create)

    assert applied.applied and applied.sku
    assert replay.changed is False
    with pytest.raises(ValueError, match="collision"):
        catalog.create_product_variant(
            conn,
            catalog.CreateProductVariant(
                **{**create.__dict__, "target_price": 73.0}
            ),
        )

    seasonality = catalog.set_sku_seasonality(
        conn,
        catalog.SetSkuSeasonality(
            command_id="CATALOG-SEASONALITY-001",
            sim_date=day,
            sku=applied.sku,
            seasonality_profile="holiday_q4",
            actor_id="dm",
            decision_id=f"DME-LAUNCH-{applied.sku}",
        ),
    )
    discontinued = catalog.discontinue_sku(
        conn,
        catalog.DiscontinueSku(
            command_id="SKU-DISCONTINUE-20260406-0001",
            sim_date=day,
            sku=applied.sku,
            actor_id="product",
            decision_id="DEC-20260406-product",
        ),
    )
    unauthorized = catalog.discontinue_sku(
        conn,
        catalog.DiscontinueSku(
            command_id="SKU-DISCONTINUE-UNAUTHORIZED",
            sim_date=day,
            sku="SKU-0101",
            actor_id="finance",
            decision_id="DEC-20260406-finance",
        ),
    )
    invalid_profile = catalog.set_sku_seasonality(
        conn,
        catalog.SetSkuSeasonality(
            command_id="CATALOG-SEASONALITY-INVALID",
            sim_date=day,
            sku="SKU-0101",
            seasonality_profile="summer",
            actor_id="dm",
            decision_id="DME-LAUNCH-SKU-0101",
        ),
    )
    assert seasonality.applied
    assert discontinued.applied
    assert unauthorized.reason_code is catalog.ReasonCode.INSUFFICIENT_AUTHORITY
    assert invalid_profile.reason_code is catalog.ReasonCode.INVALID_REQUEST
    catalog.assert_day_commit_consistent(conn, day)
    catalog.assert_consistent(conn)

    catalog.rewind_day(conn, day)
    assert conn.execute(
        "SELECT count(*) FROM catalog.skus WHERE sku = ?", [applied.sku]
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT is_active FROM catalog.skus WHERE sku = 'SKU-0101'"
    ).fetchone() == (True,)


@pytest.mark.parametrize(
    ("blocker", "detail_key", "expected"),
    [
        (
            "active_placement",
            "active_placement_ids",
            ["PLC-DISCONTINUATION-BLOCK"],
        ),
        (
            "open_demand",
            "open_wholesale_order_ids",
            ["WO-DISCONTINUATION-BLOCK"],
        ),
        (
            "positive_forecast",
            "positive_forecast_ids",
            ["FC-DISCONTINUATION-BLOCK"],
        ),
        (
            "nonterminal_inbound",
            "nonterminal_inbound_po_ids",
            ["PO-DISCONTINUATION-BLOCK"],
        ),
    ],
)
def test_discontinuation_rejects_exact_operational_commitments_and_replays(
    tmp_path,
    blocker,
    detail_key,
    expected,
):
    conn, day = _world(tmp_path, f"catalog-discontinuation-{blocker}.duckdb")
    sku = "SKU-0202"
    if blocker == "active_placement":
        conn.execute(
            """
            INSERT INTO wholesale.placements
                (placement_id, account_id, sku, start_date, end_date, doors,
                 wholesale_price, base_wholesale_price,
                 weekly_sellthrough_target, status)
            VALUES (?, 'ACC-001', ?, ?, ?, 100, 52.80, 52.80, 25, 'active')
            """,
            [
                expected[0],
                sku,
                date(2026, 1, 1),
                date(2026, 12, 31),
            ],
        )
    elif blocker == "open_demand":
        conn.execute(
            """
            INSERT INTO wholesale.wholesale_orders
                (wholesale_order_id, sim_date, account_id, sku, qty_ordered,
                 qty_shipped, unit_price, order_date, requested_ship_date,
                 status)
            VALUES (?, ?, 'ACC-001', ?, 90, 0, 52.80, ?, ?, 'pending')
            """,
            [expected[0], day, sku, day, day],
        )
        conn.execute(
            """
            INSERT INTO wholesale.wholesale_order_items
                (wholesale_order_item_id, wholesale_order_id, sim_date, sku,
                 qty, unit_price)
            VALUES ('WOI-DISCONTINUATION-BLOCK', ?, ?, ?, 90, 52.80)
            """,
            [expected[0], day, sku],
        )
    elif blocker == "positive_forecast":
        conn.execute(
            """
            INSERT INTO comms.forecasts
                (forecast_id, sim_date, forecast_month, sku, forecast_units,
                 author_role, method)
            VALUES (?, ?, ?, ?, 1200, 'product', 'sop_sku_plan')
            """,
            [expected[0], day, date(2026, 5, 1), sku],
        )
    else:
        conn.execute(
            """
            INSERT INTO ops.purchase_orders
                (po_id, sim_date, supplier_id, sku, qty, status)
            VALUES (?, ?, 'SUP-002', ?, 800, 'in_production')
            """,
            [expected[0], day, sku],
        )

    command = catalog.DiscontinueSku(
        command_id=f"SKU-DISCONTINUE-{blocker}",
        sim_date=day,
        sku=sku,
        actor_id="product",
        decision_id="DEC-20260406-product",
    )
    rejected = catalog.discontinue_sku(conn, command)
    replay = catalog.discontinue_sku(conn, command)

    assert (
        rejected.outcome,
        rejected.reason_code,
        rejected.changed,
    ) == (
        "rejected",
        catalog.ReasonCode.OPERATIONAL_COMMITMENTS_OPEN,
        False,
    )
    assert replay == catalog.CommandResult(
        sku=sku,
        outcome="rejected",
        reason_code=catalog.ReasonCode.OPERATIONAL_COMMITMENTS_OPEN,
        changed=False,
    )
    assert conn.execute(
        "SELECT is_active, discontinued_date FROM catalog.skus WHERE sku = ?",
        [sku],
    ).fetchone() == (True, None)
    raw_detail = conn.execute(
        "SELECT detail FROM workflow.events WHERE event_id = ?",
        [f"EVT-{command.command_id}"],
    ).fetchone()[0]
    detail = json.loads(raw_detail)
    assert detail[detail_key] == expected
    assert detail["active_placement_count"] == (
        1 if blocker == "active_placement" else 0
    )
    assert detail["open_demand_units"] == (
        90 if blocker == "open_demand" else 0
    )
    assert detail["positive_forecast_units"] == (
        1200 if blocker == "positive_forecast" else 0
    )
    assert detail["nonterminal_inbound_units"] == (
        800 if blocker == "nonterminal_inbound" else 0
    )

    catalog.assert_day_commit_consistent(conn, day)
    catalog.assert_consistent(conn)
    catalog.rewind_day(conn, day)
    assert conn.execute(
        "SELECT is_active, discontinued_date FROM catalog.skus WHERE sku = ?",
        [sku],
    ).fetchone() == (True, None)


def test_catalog_rewind_restores_existing_sku_fields(tmp_path):
    conn, day = _world(tmp_path, "catalog-rewind.duckdb")
    before = conn.execute(
        """
        SELECT is_active, discontinued_date, seasonality_profile
        FROM catalog.skus WHERE sku = 'SKU-0101'
        """
    ).fetchone()
    catalog.set_sku_seasonality(
        conn,
        catalog.SetSkuSeasonality(
            command_id="CATALOG-SEASONALITY-EXISTING",
            sim_date=day,
            sku="SKU-0101",
            seasonality_profile="spring_summer",
            actor_id="dm",
            decision_id="DME-LAUNCH-SKU-0101",
        ),
    )
    catalog.discontinue_sku(
        conn,
        catalog.DiscontinueSku(
            command_id="SKU-DISCONTINUE-EXISTING",
            sim_date=day,
            sku="SKU-0101",
            actor_id="product",
            decision_id="DEC-20260406-product",
        ),
    )

    catalog.rewind_day(conn, day)

    after = conn.execute(
        """
        SELECT is_active, discontinued_date, seasonality_profile
        FROM catalog.skus WHERE sku = 'SKU-0101'
        """
    ).fetchone()
    assert after == before


def test_day_purge_restores_catalog_and_removes_new_headcount_request(tmp_path):
    conn, day = _world(tmp_path, "master-data-day-purge.duckdb")
    capture_before_day(conn, day)
    before = conn.execute(
        """
        SELECT is_active, discontinued_date, seasonality_profile
        FROM catalog.skus WHERE sku = 'SKU-0101'
        """
    ).fetchone()
    catalog.set_sku_seasonality(
        conn,
        catalog.SetSkuSeasonality(
            command_id="CATALOG-SEASONALITY-PURGE",
            sim_date=day,
            sku="SKU-0101",
            seasonality_profile="spring_summer",
            actor_id="dm",
            decision_id="DME-LAUNCH-SKU-0101",
        ),
    )
    catalog.discontinue_sku(
        conn,
        catalog.DiscontinueSku(
            command_id="SKU-DISCONTINUE-PURGE",
            sim_date=day,
            sku="SKU-0101",
            actor_id="product",
            decision_id="DEC-20260406-product",
        ),
    )
    headcount.request_requisition(
        conn,
        headcount.RequestHeadcountRequisition(
            command_id="CEO-REQUEST-PURGE",
            sim_date=day,
            request_id="REQ-CEO-PURGE",
            department_id="DEPT-WAREHOUSE",
            role_title="Dock planner",
            salary=75_000,
            justification="Relieve receiving congestion.",
            actor_id="ceo",
            decision_id="DEC-20260406-ceo",
        ),
    )

    _purge_day(conn, day)

    assert conn.execute(
        """
        SELECT is_active, discontinued_date, seasonality_profile
        FROM catalog.skus WHERE sku = 'SKU-0101'
        """
    ).fetchone() == before
    assert conn.execute(
        "SELECT count(*) FROM hr.requisitions WHERE req_id = 'REQ-CEO-PURGE'"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE sim_date = ?", [day]
    ).fetchone() == (0,)
