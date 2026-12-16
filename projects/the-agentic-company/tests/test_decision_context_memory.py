"""Persistent, self-compacted working memory for company agents."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from pydantic import ValidationError
from test_agents import (
    CANNED_CEO,
    START_DATE,
    build_world,
    canned_marketing_plan,
    settings,
)

from agentic_company.action_surface import find_memo_mismatches
from agentic_company.agents import dashboards
from agentic_company.agents import dm as dm_agent
from agentic_company.agents.base import json_schema_for
from agentic_company.agents.departments import _record_decision
from agentic_company.agents.schemas import (
    CEODecision,
    MarketingPlan,
    SupplyPlan,
)


def _empty_supply_plan(**overrides) -> dict:
    return {
        "purchase_orders": [],
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "cancel_purchase_order_ids": [],
        "expedite_skus": [],
        "expedite_purchase_order_ids": [],
        "exception_dispositions": [],
        "rationale": "No supply action is warranted this cadence.",
        "memo_summary": "Supply settings are unchanged.",
        **overrides,
    }


def test_journal_defaults_for_legacy_payloads_and_enforces_the_hard_cap():
    legacy = SupplyPlan.model_validate(_empty_supply_plan())
    assert legacy.journal == ""

    exact_limit = SupplyPlan.model_validate(
        _empty_supply_plan(journal="x" * 1500)
    )
    assert len(exact_limit.journal) == 1500

    with pytest.raises(ValidationError, match="at most 1500 characters"):
        SupplyPlan.model_validate(_empty_supply_plan(journal="x" * 1501))

    wire_field = json_schema_for(SupplyPlan)["properties"]["journal"]
    assert "maxLength" not in wire_field
    assert "at most 1500 characters long" in wire_field["description"]


def test_journal_prose_is_not_mistaken_for_a_current_executable_action():
    future_note = (
        "We are launching a promotion after the replenishment arrives; "
        "recheck inventory next cadence."
    )
    retained = MarketingPlan.model_validate(
        {**canned_marketing_plan(), "journal": future_note}
    )
    assert retained.journal == future_note
    assert retained.prose_action_mismatches() == []

    narrated = MarketingPlan.model_validate(
        {
            **canned_marketing_plan(),
            "rationale": future_note,
            "journal": "",
        }
    )
    [mismatch] = narrated.prose_action_mismatches()
    assert "prose commits to promotion" in mismatch.message


def test_journal_round_trips_by_role_and_empty_latest_notes_clear_old_memory(
    tmp_path,
):
    conn = build_world(tmp_path, "decision-context-memory.duckdb")
    weekly_notes = (
        "- Paid social remains below the rest of the mix.\n"
        "- Recheck after the next attribution window."
    )
    ceo_notes = "Watch the cash buffer before approving another growth bet."

    fresh = dashboards.render_briefing("marketing", conn, START_DATE)
    assert "## Your working notes" in fresh
    assert (
        "(none yet — whatever you write in `journal` this turn appears here next time)"
        in fresh
    )

    marketing = MarketingPlan.model_validate(
        {**canned_marketing_plan(), "journal": weekly_notes}
    )
    ceo = CEODecision.model_validate({**CANNED_CEO, "journal": ceo_notes})
    _record_decision(conn, START_DATE, "marketing", marketing, None)
    _record_decision(conn, START_DATE, "ceo", ceo, None)

    stored = json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.decisions "
            "WHERE sim_date = ? AND agent_role = 'marketing'",
            [START_DATE],
        ).fetchone()[0]
    )
    assert stored["journal"] == weekly_notes
    assert "rationale" not in stored and "memo_summary" not in stored

    same_day_rerender = dashboards.render_briefing(
        "marketing", conn, START_DATE
    )
    assert f"## Your working notes\n{weekly_notes}\n" in same_day_rerender

    marketing_briefing = dashboards.render_briefing(
        "marketing", conn, START_DATE + timedelta(days=7)
    )
    assert f"## Your working notes\n{weekly_notes}\n" in marketing_briefing
    assert ceo_notes not in marketing_briefing

    ceo_briefing = dashboards.render_briefing(
        "ceo", conn, START_DATE + timedelta(days=35), settings=settings()
    )
    assert f"## Your working notes\n{ceo_notes}\n" in ceo_briefing
    assert weekly_notes not in ceo_briefing

    cleared = MarketingPlan.model_validate(
        {**canned_marketing_plan(), "journal": ""}
    )
    _record_decision(
        conn,
        START_DATE + timedelta(days=7),
        "marketing",
        cleared,
        None,
    )
    cleared_briefing = dashboards.render_briefing(
        "marketing", conn, START_DATE + timedelta(days=14)
    )
    assert weekly_notes not in cleared_briefing
    assert "(none yet — whatever you write in `journal`" in cleared_briefing
    conn.close()


def test_journal_action_language_does_not_create_a_memo_mismatch(tmp_path):
    conn = build_world(tmp_path, "journal-memo-isolation.duckdb")
    plan = MarketingPlan.model_validate(
        {
            **canned_marketing_plan(),
            "journal": "We are launching a promotion after inventory recovers.",
        }
    )
    _record_decision(conn, START_DATE, "marketing", plan, None)

    assert find_memo_mismatches(conn, START_DATE, START_DATE) == []
    conn.close()


def test_dm_briefing_sees_department_working_notes(tmp_path):
    conn = build_world(tmp_path, "dm-journal.duckdb")
    note = "Forecasts have run hot twice; hold the next buy to observed demand."
    rationale = "The latest forecast still overstates near-term demand."
    plan = SupplyPlan.model_validate(
        _empty_supply_plan(rationale=rationale, journal=note)
    )
    _record_decision(conn, START_DATE, "supply_chain", plan, None)

    briefing = dm_agent.render_dm_briefing(
        conn, START_DATE + timedelta(days=1), settings()
    )
    assert "## What they have been telling themselves (private reasoning)" in briefing
    assert f"rationale: {rationale}" in briefing
    assert f"working notes: {note}" in briefing
    conn.close()
