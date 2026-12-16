from __future__ import annotations

import inspect
from dataclasses import replace
from datetime import date, timedelta

import pytest

from agentic_company.agents import departments, sales_actions, weekly_actions
from agentic_company.db.migrate import init_db
from agentic_company.erp import commercial
from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def _world(tmp_path, name: str):
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn, date(2026, 4, 1))
    return conn, opening + timedelta(days=1)


def test_sales_commitment_is_authorized_replay_safe_and_rewindable(tmp_path):
    conn, sim_date = _world(tmp_path, "sales-commercial.duckdb")
    before = conn.execute(
        "SELECT placement_id, weekly_sellthrough_target "
        "FROM wholesale.placements WHERE account_id = 'ACC-001' "
        "ORDER BY placement_id"
    ).fetchall()
    command = commercial.ApplySalesCommitment(
        command_id="SALES-COMMIT-TEST-0001",
        sim_date=sim_date,
        decision_id="DEC-TEST-SALES",
        actor_id="sales",
        account_id="ACC-001",
        requested_monthly_units=4_000,
    )

    applied = commercial.apply_sales_commitment(conn, command)
    replay = commercial.apply_sales_commitment(conn, command)

    assert applied.outcome == "accepted"
    assert applied.reason_code == commercial.SalesReasonCode.APPLIED
    assert applied.changed is True
    assert replay.changed is False
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_id = ?",
        ["EVT-SALES-COMMIT-TEST-0001"],
    ).fetchone() == (1,)
    commercial.assert_day_commit_consistent(conn, sim_date)

    with pytest.raises(ValueError, match="collision"):
        commercial.apply_sales_commitment(
            conn,
            replace(command, requested_monthly_units=4_001),
        )

    commercial.rewind_day(
        conn,
        sim_date,
        actor_ids=("sales",),
        delete_events=True,
    )
    assert conn.execute(
        "SELECT placement_id, weekly_sellthrough_target "
        "FROM wholesale.placements WHERE account_id = 'ACC-001' "
        "ORDER BY placement_id"
    ).fetchall() == before
    assert commercial.apply_sales_commitment(conn, command).changed is True

    unauthorized = commercial.apply_sales_commitment(
        conn,
        replace(
            command,
            command_id="SUPPLY-COMMIT-TEST-0001",
            actor_id="supply_chain",
        ),
    )
    assert (
        unauthorized.outcome,
        unauthorized.reason_code,
    ) == (
        "rejected",
        commercial.SalesReasonCode.INSUFFICIENT_AUTHORITY,
    )
    conn.close()


def test_campaign_command_persists_rejections_and_exact_replay(tmp_path):
    conn, sim_date = _world(tmp_path, "marketing-commercial.duckdb")
    command = commercial.CreateCampaign(
        command_id="MARKETING-CAMPAIGN-TEST-0001",
        campaign_id="CMP-TEST-0001",
        sim_date=sim_date,
        decision_id="DEC-TEST-MARKETING",
        actor_id="marketing",
        name="Spring test",
        channel="dtc",
        start_date=sim_date,
        end_date=sim_date + timedelta(days=7),
        sku_scope=("SKU-0101",),
        discount_pct=0.15,
    )

    applied = commercial.create_campaign(conn, command)
    replay = commercial.create_campaign(conn, command)

    assert applied == commercial.CampaignCommandResult(
        "CMP-TEST-0001",
        "accepted",
        commercial.CampaignReasonCode.APPLIED,
        True,
    )
    assert replay.changed is False
    commercial.assert_day_commit_consistent(conn, sim_date)
    with pytest.raises(ValueError, match="collision"):
        commercial.create_campaign(
            conn,
            replace(command, discount_pct=0.16),
        )

    unknown = commercial.create_campaign(
        conn,
        replace(
            command,
            command_id="MARKETING-CAMPAIGN-TEST-0002",
            campaign_id="CMP-TEST-0002",
            sku_scope=("SKU-NOT-REAL",),
        ),
    )
    assert (
        unknown.outcome,
        unknown.reason_code,
    ) == ("rejected", commercial.CampaignReasonCode.UNKNOWN_SKU)
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE event_id = 'EVT-COMMERCIAL-MARKETING-CAMPAIGN-TEST-0002'"
    ).fetchone() == ("rejected", "unknown_sku")

    commercial.rewind_day(
        conn,
        sim_date,
        actor_ids=("marketing",),
        delete_events=True,
    )
    assert conn.execute(
        "SELECT count(*) FROM marketing.campaigns "
        "WHERE campaign_id LIKE 'CMP-TEST-%'"
    ).fetchone() == (0,)
    conn.close()


def test_agent_commercial_modules_do_not_own_business_dml():
    source = "\n".join(
        inspect.getsource(module)
        for module in (sales_actions, weekly_actions, departments)
    ).casefold()
    forbidden = (
        "update wholesale.placements",
        "insert into marketing.campaigns",
        "delete from marketing.campaigns",
    )
    assert all(statement not in source for statement in forbidden)
