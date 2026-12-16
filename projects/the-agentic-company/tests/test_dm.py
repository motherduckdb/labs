"""Milestone 4: the Market, negotiations, and the four endings.

Nothing here touches the network. The DM, the counterparties it plays, and the
department heads all answer from canned payloads through the same `FakeLLM`
backend the Milestone 3 tests use, so the whole world turn — briefing, typed
event, parameter modifier, physics — runs offline and deterministically.

The end-state detectors are tested against *fabricated* quarterly histories
rather than simulated ones. Growing a fixture company for three sim-years to
watch an IPO fire would take minutes per assertion and would test the engine's
growth rate, not the detector. Writing twelve quarters of `pnl_daily` directly
tests exactly the thing that is supposed to be under test: the arithmetic that
decides whether this company gets to ring a bell.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from pydantic import ValidationError
from fixtures import seed_fixture_world
from test_agents import (
    FIXTURE_SKUS,
    FakeLLM,
    build_world,
    full_payloads,
    settings,
)

from agentic_company.agents import build_all_hooks
from agentic_company.agents import dm as dm_agent
from agentic_company.agents import negotiation
from agentic_company.agents.base import AgentRunner, LineStopped
from agentic_company.agents.schemas import (
    CEODecision,
    DMWeeklyTurn,
    LineReviewOutcome,
    SupplierQuote,
)
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine.params import resolve_params
from agentic_company.erp.liquidity import liquidity_coverage
from agentic_company.engine.replay_state import capture_before_day
from agentic_company.simulation import SimulationEnded, _purge_day, run_tick
from agentic_company.state import (
    append_run_log,
    init_state,
    read_state,
    transaction_is_usable,
    write_state,
)

from agentic_company import endstates

START_DATE = date(2026, 3, 2)  # a Monday, and the first Monday of March


class RecordingLLM(FakeLLM):
    """`FakeLLM` that also keeps every prompt, so leaks can be asserted against."""

    def __init__(self, payloads, **kwargs):
        super().__init__(payloads, **kwargs)
        self.prompts: list[tuple[str, str]] = []

    def complete(self, *, model, messages, response_format, max_tokens):
        name = (response_format or {}).get("json_schema", {}).get("name", "")
        user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        self.prompts.append((name, user))
        return super().complete(
            model=model,
            messages=messages,
            response_format=response_format,
            max_tokens=max_tokens,
        )

    def prompts_for(self, schema: str) -> list[str]:
        return [content for name, content in self.prompts if name == schema]


# ================================================================ canned market


DM_TRACE = "Two retail buyers mentioned the category feeling soft going into the month."


def canned_dm_turn(fire_on: date | None = None):
    """A world turn that fires one demand shift, on one specific week.

    The DM runs every Monday. A payload that emitted an event unconditionally
    would stack seven overlapping demand shifts across a 45-day run, which is
    not what the DM does and not what these tests are measuring.
    """

    def payload(briefing: str) -> dict:
        if fire_on is not None and f"world turn, {fire_on}" not in briefing:
            return {"events": [], "market_commentary": "Holding. Nothing to add this week."}
        return {
            "events": [
                {
                    "event_type": "demand_shift",
                    "start_date": str(fire_on),
                    "duration_days": 3,
                    "narrative": "Category demand softens as a competitor floods the channel.",
                    "observable_trace": DM_TRACE,
                    "scope": "dtc",
                    "sku_scope": [],
                    "demand_multiplier": 0.5,
                }
            ],
            "market_commentary": "Squeezing DTC for three days to see whether Marketing notices.",
        }

    return payload


CANNED_MARKET_BRIEF = {
    "state_of_the_market": "Freight is normalising; the bottle platform is over-distributed.",
    "active_arcs": ["supplier quality drift at SUP-001"],
    "intended_pressure": "Let the quality drift surface as returns before doing anything else.",
}


def test_weekly_world_turn_rejects_more_than_three_events():
    event = {
        "event_type": "demand_shift",
        "start_date": START_DATE,
        "duration_days": 3,
        "narrative": "A bounded category shock.",
        "observable_trace": "Retail scan data shows the change.",
        "scope": "dtc",
        "sku_scope": [],
        "demand_multiplier": 0.9,
    }

    with pytest.raises(ValidationError, match="at most 3 items"):
        DMWeeklyTurn(
            events=[event, event, event, event],
            market_commentary="Four simultaneous shocks exceed the weekly limit.",
        )


def test_weekly_world_turn_rejects_runaway_repeated_event_prose():
    with pytest.raises(ValidationError, match="at most 2000 characters"):
        DMWeeklyTurn(
            market_commentary="Applying one bounded retailer policy shock.",
            events=[
                {
                    "event_type": "retailer_policy_change",
                    "start_date": START_DATE,
                    "duration_days": 30,
                    "narrative": "A retailer tightens vendor compliance.",
                    "observable_trace": "Event starts April 13. " * 200,
                    "account_id": "ACC-001",
                    "policy_summary": "Tighter fill-rate enforcement.",
                    "fill_rate_requirement": 0.97,
                }
            ],
        )


def test_one_time_order_requires_executable_order_terms():
    event = {
        "event_type": "windfall",
        "kind": "one_time_order",
        "start_date": START_DATE,
        "duration_days": 1,
        "narrative": "An account offers to buy closeout inventory.",
        "amount_usd": 750.0,
        "sku_scope": ["SKU-0101"],
    }
    with pytest.raises(ValidationError, match="requires an account_id"):
        DMWeeklyTurn(
            events=[event],
            market_commentary="A closeout buyer is available.",
        )

    valid = DMWeeklyTurn(
        events=[
            {
                **event,
                "account_id": "ACC-001",
                "qty": 10,
                "unit_price": 75.0,
            }
        ],
        market_commentary="A closeout buyer is available.",
    )
    assert valid.events[0].amount_usd == 750.0

    with pytest.raises(ValidationError, match="must equal qty times unit_price"):
        DMWeeklyTurn(
            events=[
                {
                    **event,
                    "account_id": "ACC-001",
                    "qty": 10,
                    "unit_price": 70.0,
                }
            ],
            market_commentary="A closeout buyer is available.",
        )


CANNED_LAUNCH_RECEPTION = {
    "sku": "SKU-0105",
    "base_weekly_demand": 300,
    "incremental_share": 0.35,
    "seasonality_profile": "holiday_q4",
    "growth_rate_weekly": 0.02,
    "decay_half_life_weeks": 40,
    "peak_week": 8,
    "narrative": "It finds an audience, slowly, and never becomes the hero colourway.",
    "private_reasoning": "Plausible for a fourth colourway on a mature platform.",
}

CANNED_OPENING = {
    "public_message": "We would like to hold our assortment and add two SKUs.",
    "headline_ask": "hold assortment, add two SKUs, no price concession",
    "private_notes": "We cannot actually service more doors, but losing shelf is worse.",
}

CANNED_COUNTER = {
    "public_message": "Your fill rate has been a problem. We will talk about doors after price.",
    "private_reasoning": "They are desperate for the shelf; I can take four points of margin.",
    "reservation": "I will renew at flat doors even with no concession.",
    "reservation_price": 0.0,
}

CANNED_RESPONSE = {
    "accept": True,
    "public_message": "We can do three points on the bottle platform if doors hold.",
    "private_notes": "Three points hurts, but the alternative is explaining a lost account.",
}

LINE_REVIEW_TERMS = {
    "skus": ["SKU-0101", "SKU-0102"],
    "doors_awarded": 1600,
    "sku_door_awards": [
        {"sku": "SKU-0101", "doors": 800},
        {"sku": "SKU-0102", "doors": 800},
    ],
    "price_concession_pct": 0.03,
    "sku_price_concessions": [],
    "fill_rate_requirement": 0.97,
    "chargeback_rate": 0.04,
    "term_months": 12,
}

LINE_REVIEW_OPENING = {
    "terms": LINE_REVIEW_TERMS,
    "private_notes": CANNED_OPENING["private_notes"],
}

LINE_REVIEW_COUNTER = {
    "terms": {
        **LINE_REVIEW_TERMS,
        "price_concession_pct": 0.04,
    },
    "private_reasoning": CANNED_COUNTER["private_reasoning"],
    "reservation": CANNED_COUNTER["reservation"],
    "reservation_price": CANNED_COUNTER["reservation_price"],
}

LINE_REVIEW_RESPONSE = {
    "accept": True,
    "counter_terms": None,
    "private_notes": CANNED_RESPONSE["private_notes"],
}

LINE_REVIEW_RULING = {
    "accept_company_counter": False,
    "private_reasoning": "Cutting them back now sets up taking the platform next year.",
}

CANNED_LINE_REVIEW = {
    "account_id": "ACC-001",
    "outcome": "reduced",
    "skus_awarded": ["SKU-0101", "SKU-0102"],
    "doors_awarded": 1600,
    "sku_door_awards": [
        {"sku": "SKU-0101", "doors": 800},
        {"sku": "SKU-0102", "doors": 800},
    ],
    "price_concession_pct": 0.03,
    "fill_rate_requirement": 0.97,
    "chargeback_rate": 0.04,
    "term_months": 12,
    "private_reasoning": "Cutting them back now sets up taking the platform next year.",
}

CANNED_LINE_REVIEW_KEPT = {
    **CANNED_LINE_REVIEW,
    "outcome": "kept",
    "skus_awarded": ["SKU-0101", "SKU-0102"],
    "doors_awarded": 1600,
    "price_concession_pct": 0.01,
    "fill_rate_requirement": 0.96,
    "chargeback_rate": 0.03,
}

CANNED_LOAN_TERMS = {
    "approved": True,
    "principal": 2_000_000.0,
    "interest_rate": 0.115,
    "term_months": 36,
    "origination_fee_pct": 0.015,
    "covenants": ["Minimum fixed-charge coverage 1.20x, tested quarterly."],
    "collateral": "All-asset lien behind the revolver.",
    "narrative": "Approved at $2.0M for 36 months at 11.5% with a 1.5% fee.",
    "private_reasoning": "Priced for the working-capital hole they have not admitted to.",
}

CANNED_SUPPLIER_QUOTE = {
    "supplier_id": "SUP-003",
    "sku": "Trailhead Cooler",
    "unit_cost": 18.40,
    "tooling_cost": 61_000.0,
    "moq_units": 3000,
    "lead_time_days": 52,
    "deposit_pct": 0.35,
    "payment_terms_days": 15,
    "valid_until": "2026-06-01",
    "narrative": "Quoted at $18.40 on a 3,000-unit MOQ, 52-day lead, 35% deposit.",
    "private_reasoning": "First program from this brand; no volume price and a fat deposit.",
}

CANNED_RESCUE_DECLINED = {
    "approved": False,
    "facility_type": "none",
    "amount": 0.0,
    "interest_rate": 0.0,
    "equity_dilution_pct": 0.0,
    "conditions": [],
    "narrative": "We are not in a position to extend further credit.",
    "private_reasoning": "There is no business here worth another dollar. Let it go.",
}

CANNED_RESCUE_APPROVED = {
    "approved": True,
    "facility_type": "bridge_loan",
    "amount": 1_500_000.0,
    "interest_rate": 0.19,
    "equity_dilution_pct": 0.12,
    "conditions": ["Weekly cash reporting.", "No inventory buys above $250k without consent."],
    "narrative": "A $1.5M bridge at 19% with warrants. This is the last one.",
    "private_reasoning": "Priced to be repaid or to own them. Either outcome is acceptable.",
}

CANNED_BOARD_MEMO = {
    "subject": "Quarterly review",
    "body": "Revenue held, margin did not. The constraint is inventory, not demand.",
    "attendees": ["CEO", "CFO", "Chair"],
    "department_kpis": [
        {
            "department_id": "DEPT-SUPPLYCHAIN",
            "metric_key": "inventory_days_on_hand",
            "target": 60.0,
        },
    ],
}

CANNED_BOARD_FEEDBACK = {
    "pressure": (
        "Supply Chain is the problem and the target says so. We are not funding "
        "another quarter of cover."
    ),
    "private_reasoning": "Push on the one number they can actually move.",
}


def dm_payloads(fire_on: date | None = None) -> dict[str, object]:
    """Every schema the market side of the game can be asked for."""
    return {
        "DMWeeklyTurn": canned_dm_turn(fire_on),
        "MarketBrief": CANNED_MARKET_BRIEF,
        "LaunchReception": CANNED_LAUNCH_RECEPTION,
        "CompanyOpening": CANNED_OPENING,
        "LineReviewCompanyOpening": LINE_REVIEW_OPENING,
        "DMCounter": CANNED_COUNTER,
        "LineReviewDMCounter": LINE_REVIEW_COUNTER,
        "CompanyResponse": CANNED_RESPONSE,
        "LineReviewCompanyResponse": LINE_REVIEW_RESPONSE,
        "LineReviewRuling": LINE_REVIEW_RULING,
        "LoanTerms": CANNED_LOAN_TERMS,
        "SupplierQuote": CANNED_SUPPLIER_QUOTE,
        "RescuePackage": CANNED_RESCUE_DECLINED,
        "BoardMemo": CANNED_BOARD_MEMO,
        "BoardFeedback": CANNED_BOARD_FEEDBACK,
    }


def runner_with(payloads: dict[str, object]) -> tuple[AgentRunner, RecordingLLM]:
    backend = RecordingLLM(payloads)
    return AgentRunner(settings(), backend=backend), backend


# ================================================================ the weekly turn


def test_dm_briefing_carries_full_information(tmp_path):
    conn = build_world(tmp_path, "dmbrief.duckdb")
    run_tick(conn, 20, echo_sanity=False)
    briefing = dm_agent.render_dm_briefing(conn, START_DATE + timedelta(days=20), settings())

    for expected in ("Difficulty telemetry", "Stress index", "Retail accounts", "Suppliers"):
        assert expected in briefing, f"the DM briefing is missing {expected!r}"
    assert "Cash $" in briefing


def test_weekly_turn_records_events_and_publishes_a_trace(tmp_path):
    conn = build_world(tmp_path, "dmturn.duckdb")
    run_tick(conn, 13, echo_sanity=False)
    monday = START_DATE + timedelta(days=14)
    runner, _backend = runner_with(dm_payloads(fire_on=monday))

    turn = dm_agent.run_weekly_turn(conn, settings(), monday, runner)
    assert turn is not None and len(turn.events) == 1

    events = conn.execute(
        "SELECT event_type, magnitude, narrative, observable_trace, payload "
        "FROM ground_truth.dm_events WHERE sim_date = ?",
        [monday],
    ).fetchall()
    assert len(events) == 1
    assert events[0][0] == "demand_shift"
    assert json.loads(events[0][4])["demand_multiplier"] == 0.5

    memo = conn.execute(
        "SELECT body FROM comms.memos WHERE sim_date = ? AND author_role = 'market'",
        [monday],
    ).fetchone()
    assert memo is not None and memo[0] == DM_TRACE


def test_a_demand_shift_moves_the_next_days_sessions(tmp_path):
    """The full chain: typed event -> parameter modifier -> fewer sessions."""
    conn = build_world(tmp_path, "dmshift.duckdb")
    run_tick(conn, 13, echo_sanity=False)
    monday = START_DATE + timedelta(days=14)

    control = init_db(tmp_path / "dmshift_control.duckdb")
    seed_fixture_world(control, START_DATE)
    run_tick(control, 15, echo_sanity=False)
    baseline = control.execute(
        "SELECT sum(sessions) FROM dtc.web_sessions_daily WHERE sim_date = ?", [monday]
    ).fetchone()[0]

    runner, _backend = runner_with(dm_payloads(fire_on=monday))
    dm_agent.run_weekly_turn(conn, settings(), monday, runner)
    run_tick(conn, 2, echo_sanity=False)

    with_event = conn.execute(
        "SELECT sum(sessions) FROM dtc.web_sessions_daily WHERE sim_date = ?", [monday]
    ).fetchone()[0]

    assert baseline > 0
    assert with_event < baseline * 0.6, (
        f"a 0.5x demand shift left sessions at {with_event} against a baseline of {baseline}"
    )
    control.close()


def test_the_market_brief_is_written_to_ground_truth(tmp_path):
    conn = build_world(tmp_path, "dmbriefwrite.duckdb")
    run_tick(conn, 5, echo_sanity=False)
    day = START_DATE + timedelta(days=6)
    runner, _backend = runner_with(dm_payloads())

    body = dm_agent.run_market_brief(conn, settings(), day, runner)
    assert body is not None and "over-distributed" in body

    row = conn.execute(
        "SELECT body, active_arcs FROM ground_truth.dm_market_briefs WHERE sim_date = ?", [day]
    ).fetchone()
    assert row is not None
    assert "supplier quality drift" in json.loads(row[1])[0]


def test_launch_reception_becomes_a_versioned_absolute_demand_contract(tmp_path):
    conn = build_world(tmp_path, "dmlaunch.duckdb")
    run_tick(conn, 10, echo_sanity=False)
    day = START_DATE + timedelta(days=11)
    runner, _backend = runner_with(dm_payloads())

    reception = dm_agent.set_launch_reception(conn, settings(), day, "SKU-0303", runner)
    assert reception is not None

    payload = json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.dm_events WHERE event_id = 'DME-LAUNCH-SKU-0303'"
        ).fetchone()[0]
    )
    assert payload["event_type"] == "launch_reception"
    assert payload["sku"] == "SKU-0303"
    assert payload["version"] == 2
    assert payload["base_weekly_demand"] == reception.base_weekly_demand
    assert payload["incremental_share"] == reception.incremental_share
    assert payload["cannibalization_share"] == pytest.approx(
        1.0 - reception.incremental_share
    )

    params = resolve_params(conn, day, persist=False)
    assert params.sku_multiplier("SKU-0303") == 1.0
    assert params.launch_weekly_demand("SKU-0303") == pytest.approx(
        reception.base_weekly_demand
    )
    assert params.launch_incremental_share("SKU-0303") == pytest.approx(
        reception.incremental_share
    )
    # The absolute curve, like the legacy multiplier curve, moves over time.
    later = resolve_params(conn, day + timedelta(days=140), persist=False)
    assert later.launch_weekly_demand("SKU-0303") != pytest.approx(
        reception.base_weekly_demand
    )


def test_launch_reception_curve_starts_when_the_sku_becomes_sellable(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "dmlaunch-future.duckdb")
    run_tick(conn, 10, echo_sanity=False)
    day = START_DATE + timedelta(days=11)
    launch_date = day + timedelta(days=30)
    conn.execute(
        "UPDATE catalog.skus SET launch_date = ? WHERE sku = 'SKU-0303'",
        [launch_date],
    )
    runner, _backend = runner_with(dm_payloads())

    reception = dm_agent.set_launch_reception(
        conn, settings(), day, "SKU-0303", runner
    )
    assert reception is not None
    payload = json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.dm_events "
            "WHERE event_id = 'DME-LAUNCH-SKU-0303'"
        ).fetchone()[0]
    )
    assert payload["start_date"] == launch_date.isoformat()
    assert resolve_params(
        conn, launch_date - timedelta(days=1), persist=False
    ).launch_weekly_demand("SKU-0303") == 0.0
    assert resolve_params(
        conn, launch_date, persist=False
    ).launch_weekly_demand("SKU-0303") == pytest.approx(
        reception.base_weekly_demand
    )
    conn.close()


def test_launch_reception_replay_is_post_physics_and_exactly_once(tmp_path):
    conn = build_world(tmp_path, "launch-reception-replay.duckdb")
    product_id = conn.execute(
        "SELECT product_id FROM catalog.skus "
        "WHERE coalesce(is_active, true) ORDER BY sku LIMIT 1"
    ).fetchone()[0]
    conn.execute(
        """
        INSERT INTO ops.product_development_queue
        (development_id, source_type, source_id, decision_id, proposed_name,
         product_id, target_price, queued_date, started_date,
         planned_completion_date, last_updated_date, status,
         base_lead_time_days, applied_lead_time_days, slots_at_start)
        VALUES ('DEV-RECEPTION-REPLAY', 'variant', 'RECEPTION-REPLAY',
                'DEC-RECEPTION-REPLAY', 'Replay Ochre', ?, 79,
                ?, ?, ?, ?, 'developing', 21, 21, 1)
        """,
        [
            product_id,
            START_DATE - timedelta(days=21),
            START_DATE - timedelta(days=21),
            START_DATE,
            START_DATE - timedelta(days=1),
        ],
    )
    runner, _backend = runner_with(dm_payloads())
    probes: list[tuple[int, bool]] = []
    replay_sku: list[str] = []

    def before_physics(current_conn, sim_date: date) -> None:
        same_day_receptions = int(
            current_conn.execute(
                "SELECT count(*) FROM ground_truth.dm_events "
                "WHERE sim_date = ? AND event_type = 'launch_reception'",
                [sim_date],
            ).fetchone()[0]
        )
        params = resolve_params(current_conn, sim_date)
        stale_modifier = bool(
            replay_sku
            and replay_sku[0] in params.sku_demand_multiplier
        )
        probes.append((same_day_receptions, stale_modifier))

    def after_physics(current_conn, sim_date: date) -> None:
        dm_agent.run_launch_receptions(
            current_conn, settings(), sim_date, runner
        )

    run_tick(
        conn,
        1,
        on_weekly_agents=before_physics,
        on_after_day=after_physics,
        run_sanity=False,
        echo_sanity=False,
    )
    replay_sku.append(
        conn.execute(
            "SELECT materialized_sku "
            "FROM ops.product_development_queue "
            "WHERE development_id = 'DEV-RECEPTION-REPLAY'"
        ).fetchone()[0]
    )
    original_orders = conn.execute(
        "SELECT count(*), coalesce(sum(total), 0) "
        "FROM dtc.orders WHERE sim_date = ?",
        [START_DATE],
    ).fetchone()

    write_state(conn, sim_date=START_DATE - timedelta(days=1))
    run_tick(
        conn,
        1,
        on_weekly_agents=before_physics,
        on_after_day=after_physics,
        run_sanity=False,
        echo_sanity=False,
    )

    assert probes == [(0, False), (0, False)]
    assert conn.execute(
        "SELECT count(*), min(sim_date), "
        "min(json_extract_string(payload, '$.sku')) "
        "FROM ground_truth.dm_events "
        "WHERE event_type = 'launch_reception'"
    ).fetchone() == (1, START_DATE, replay_sku[0])
    assert conn.execute(
        "SELECT count(*), coalesce(sum(total), 0) "
        "FROM dtc.orders WHERE sim_date = ?",
        [START_DATE],
    ).fetchone() == original_orders
    conn.close()


# ================================================================ negotiations


def test_negotiation_is_bounded_and_keeps_the_private_half_private(tmp_path):
    conn = build_world(tmp_path, "negotiate.duckdb")
    run_tick(conn, 10, echo_sanity=False)
    day = START_DATE + timedelta(days=11)
    runner, backend = runner_with(dm_payloads())

    results = negotiation.run_line_reviews(conn, settings(), day, runner)
    assert len(results) == 2, "both fixture accounts should have gone to line review"

    turns = conn.execute(
        "SELECT turn_no, speaker, message FROM comms.negotiation_transcripts "
        "WHERE negotiation_id = ? ORDER BY turn_no",
        [results[0].negotiation_id],
    ).fetchall()
    assert [t[0] for t in turns] == [1, 2, 3, 4], "a negotiation is exactly four turns"
    assert turns[0][1] == "sales"
    assert turns[1][1].startswith("Meridian Mart")

    published = " ".join(t[2] for t in turns)
    assert CANNED_COUNTER["private_reasoning"] not in published
    assert CANNED_OPENING["private_notes"] not in published

    private = conn.execute(
        "SELECT private_reasoning, opening_position, turns, final_ruling "
        "FROM ground_truth.dm_negotiations WHERE negotiation_id = ?",
        [results[0].negotiation_id],
    ).fetchone()
    assert private is not None
    assert CANNED_COUNTER["private_reasoning"] in private[0]
    assert CANNED_LINE_REVIEW_KEPT["private_reasoning"] in private[0]
    assert private[2] == 4
    assert json.loads(private[3])["outcome"] == "reduced"

    # The company side is prompted with public messages only.
    for prompt in backend.prompts_for("LineReviewCompanyResponse"):
        assert CANNED_COUNTER["private_reasoning"] not in prompt
        assert CANNED_COUNTER["reservation"] not in prompt


def test_line_review_outcome_mutates_placements(tmp_path):
    conn = build_world(tmp_path, "linereview.duckdb")
    run_tick(conn, 10, echo_sanity=False)
    day = START_DATE + timedelta(days=11)

    before = dict(
        conn.execute(
            "SELECT sku, doors FROM wholesale.placements WHERE account_id = 'ACC-001' "
            "AND coalesce(status, 'active') = 'active'"
        ).fetchall()
    )
    assert len(before) == 6

    payloads = dm_payloads()
    payloads["LineReviewDMCounter"] = {
        **LINE_REVIEW_COUNTER,
        "terms": LINE_REVIEW_TERMS,
    }
    runner, _backend = runner_with(payloads)
    negotiation.run_line_reviews(conn, settings(), day, runner)

    after = dict(
        conn.execute(
            "SELECT sku, doors FROM wholesale.placements WHERE account_id = 'ACC-001' "
            "AND coalesce(status, 'active') = 'active'"
        ).fetchall()
    )
    assert set(after) == {"SKU-0101", "SKU-0102"}, "the SKUs the buyer dropped should be ended"
    assert sum(after.values()) == pytest.approx(1600, abs=2)

    review = conn.execute(
        "SELECT outcome, doors_awarded, price_concession_pct FROM wholesale.line_reviews "
        "WHERE account_id = 'ACC-001' AND sim_date = ?",
        [day],
    ).fetchone()
    assert review == ("reduced", 1600, pytest.approx(0.03))

    account = conn.execute(
        "SELECT fill_rate_requirement, chargeback_rate FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-001'"
    ).fetchone()
    assert account == (pytest.approx(0.97), pytest.approx(0.04))


def test_line_review_conserves_doors_across_existing_and_new_skus(tmp_path):
    conn = build_world(tmp_path, "line-review-rounding.duckdb")
    day = START_DATE + timedelta(days=11)
    conn.execute(
        "INSERT INTO wholesale.placements "
        "(placement_id, account_id, sku, start_date, doors, wholesale_price, status) "
        "VALUES ('PLC-ALT-0101', 'ACC-001', 'SKU-0101', ?, 7, 29.0, 'active')",
        [START_DATE],
    )
    outcome = LineReviewOutcome(
        account_id="ACC-001",
        outcome="reduced",
        skus_awarded=["SKU-0101", "SKU-0103"],
        doors_awarded=101,
        sku_door_awards=[
            {"sku": "SKU-0101", "doors": 76},
            {"sku": "SKU-0103", "doors": 25},
        ],
        price_concession_pct=0.0,
        fill_rate_requirement=0.96,
        chargeback_rate=0.03,
        term_months=12,
    )

    negotiation._apply_line_review(conn, day, outcome, "ACC-001")

    placements = conn.execute(
        "SELECT sku, doors FROM wholesale.placements WHERE account_id = 'ACC-001' "
        "AND coalesce(status, 'active') = 'active' ORDER BY sku, placement_id"
    ).fetchall()
    assert placements == [("SKU-0101", 76), ("SKU-0103", 25)]
    assert sum(doors for _sku, doors in placements) == outcome.doors_awarded


def test_active_contract_skips_quarterly_review_and_feeds_sales_briefing(tmp_path):
    from agentic_company.agents.dashboard_sales import render_sales

    conn = build_world(tmp_path, "line-review-active-contract.duckdb")
    day = START_DATE + timedelta(days=90)
    contract_start = START_DATE
    contract_end = day + timedelta(days=180)
    conn.execute(
        "UPDATE wholesale.retail_accounts "
        "SET contract_start_date = ?, contract_end_date = ? "
        "WHERE coalesce(status, 'active') = 'active'",
        [contract_start, contract_end],
    )
    runner, backend = runner_with(dm_payloads())

    results = negotiation.run_line_reviews(conn, settings(), day, runner)

    assert results == []
    assert backend.prompts == []
    skipped = conn.execute(
        "SELECT account_id, application_outcome, reason_code, "
        "       contract_start_date, contract_end_date "
        "FROM wholesale.line_reviews ORDER BY account_id"
    ).fetchall()
    assert skipped == [
        ("ACC-001", "skipped", "active_contract", contract_start, contract_end),
        ("ACC-002", "skipped", "active_contract", contract_start, contract_end),
    ]
    briefing = render_sales(conn, day + timedelta(days=1))
    assert "## Latest line-review application outcomes" in briefing
    assert "skipped / active_contract" in briefing
    assert (
        f"{contract_start.isoformat()} through {contract_end.isoformat()}"
        in briefing
    )
    conn.close()


def test_line_review_application_rejection_replaces_public_ruling(tmp_path):
    conn = build_world(tmp_path, "line-review-public-rejection.duckdb")
    day = START_DATE + timedelta(days=11)
    before = conn.execute(
        "SELECT placement_id, status, end_date FROM wholesale.placements "
        "ORDER BY placement_id"
    ).fetchall()
    payloads = dm_payloads()
    payloads["LineReviewDMCounter"] = {
        "terms": {
            "skus": ["SKU-NOT-REAL"],
            "doors_awarded": 100,
            "sku_door_awards": [{"sku": "SKU-NOT-REAL", "doors": 100}],
            "price_concession_pct": 0.0,
            "sku_price_concessions": [],
            "fill_rate_requirement": 0.97,
            "chargeback_rate": 0.04,
            "term_months": 12,
        },
        "private_reasoning": "Try to force a nonexistent private-label SKU.",
        "reservation": "No award without that SKU.",
        "reservation_price": None,
    }
    runner, _backend = runner_with(payloads)

    results = negotiation.run_line_reviews(conn, settings(), day, runner)

    assert len(results) == 2
    assert conn.execute(
        "SELECT placement_id, status, end_date FROM wholesale.placements "
        "ORDER BY placement_id"
    ).fetchall() == before
    applications = conn.execute(
        "SELECT application_outcome, reason_code FROM wholesale.line_reviews "
        "ORDER BY account_id"
    ).fetchall()
    assert applications == [
        ("rejected", "unknown_sku"),
        ("rejected", "unknown_sku"),
    ]
    public_ruling = conn.execute(
        "SELECT message FROM comms.negotiation_transcripts "
        "WHERE negotiation_id = ? AND turn_no = 4",
        [results[0].negotiation_id],
    ).fetchone()[0]
    assert public_ruling == (
        "Application rejected for ACC-001: unknown_sku. "
        "Existing contract and placements remain in force."
    )
    conn.close()


_JUSTIFIED_ASK = (
    "The Q4 build commits $4.1M of deposits and balances across September and "
    "October against $3.6M of cash, and the wholesale collections behind it do "
    "not land until November. The facility covers that dated gap."
)


def _record_loan_request(conn, day, *, amount: float, justification: str) -> None:
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary, llm_call_id) "
        "VALUES ('DEC-LOAN', ?, 'finance', 'finance_plan', ?, '', '', NULL)",
        [
            day,
            json.dumps(
                {
                    "loan_request": {
                        "amount": amount,
                        "purpose": "fund the Q4 inventory build",
                        "requested_term_months": 36,
                        "surplus_liquidity_justification": justification,
                    }
                }
            ),
        ],
    )


def test_an_approved_loan_commits_capacity_and_only_the_fee_moves_cash(tmp_path):
    conn = build_world(tmp_path, "loan.duckdb")
    run_tick(conn, 20, echo_sanity=False)
    # The next day the turn loop will simulate — the facility is negotiated in
    # that morning's agent phase and settles in that evening's physics.
    day = START_DATE + timedelta(days=20)

    _record_loan_request(conn, day, amount=2_500_000.0, justification=_JUSTIFIED_ASK)
    runner, _backend = runner_with(dm_payloads())
    result = negotiation.run_pending_loan_requests(conn, settings(), day, runner)
    assert result is not None

    facility = conn.execute(
        "SELECT facility_type, principal, interest_rate, drawn_amount, covenant_notes, "
        "       committed_amount, origination_fee, outstanding_balance "
        "FROM finance.debt_facilities WHERE facility_id = ?",
        [f"FAC-DM-{day:%Y%m%d}"],
    ).fetchone()
    assert facility is not None
    assert float(facility[1]) == pytest.approx(2_000_000.0), "the bank funded less than asked"
    assert float(facility[2]) == pytest.approx(0.115)
    # The commitment is the whole principal; nothing is drawn and nothing is owed
    # until the company borrows against it.
    assert float(facility[5]) == pytest.approx(2_000_000.0)
    assert float(facility[3]) == pytest.approx(0.0)
    assert float(facility[7]) == pytest.approx(0.0)
    # The 1.5% origination fee is owed whether or not it ever draws.
    assert float(facility[6]) == pytest.approx(30_000.0)
    assert "fixed-charge coverage" in facility[4]

    cash_before = conn.execute(
        "SELECT closing_cash FROM finance.cash_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [day],
    ).fetchone()[0]
    result_tick = run_tick(conn, 1, echo_sanity=False)
    assert result_tick.ok

    cash = conn.execute(
        "SELECT cash_in_financing, cash_out_debt_service, closing_cash "
        "FROM finance.cash_daily WHERE sim_date = ?",
        [day],
    ).fetchone()
    assert float(cash[0]) == pytest.approx(0.0), "a commitment is not a drawdown"
    assert float(cash[1]) <= -30_000.0, "the origination fee is cash out"
    assert float(cash[2]) < float(cash_before) + 2_000_000.0

    fee = conn.execute(
        "SELECT account_code, round(debit, 2), round(credit, 2) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_origination' AND ref_id = ? "
        "ORDER BY account_code",
        [f"FAC-DM-{day:%Y%m%d}"],
    ).fetchall()
    assert fee == [("1000", 0.0, 30_000.0), ("6600", 30_000.0, 0.0)]
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_funding' AND ref_id = ?",
        [f"FAC-DM-{day:%Y%m%d}"],
    ).fetchone()[0] == 0
    conn.close()


def test_an_ask_against_months_of_cover_never_reaches_the_bank(tmp_path):
    conn = build_world(tmp_path, "unneeded-loan.duckdb")
    run_tick(conn, 20, echo_sanity=False)
    day = START_DATE + timedelta(days=20)
    coverage = liquidity_coverage(conn, day)
    assert coverage.far_above_need, "the fixture company is not short of cash"

    _record_loan_request(conn, day, amount=2_500_000.0, justification="")
    runner, backend = runner_with(dm_payloads())
    assert negotiation.run_pending_loan_requests(conn, settings(), day, runner) is None
    assert backend.prompts == [], "the bank was approached for money the company had"

    assert conn.execute(
        "SELECT count(*) FROM finance.debt_facilities WHERE facility_id = ?",
        [f"FAC-DM-{day:%Y%m%d}"],
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE event_id = 'EVT-FINANCE-RAISE-SCREEN-DEC-LOAN'"
    ).fetchone() == ("rejected", "liquidity_above_need")
    conn.close()


def test_supplier_quote_stays_pending_until_bounded_capex_authority(tmp_path):
    conn = build_world(tmp_path, "platform.duckdb")
    run_tick(conn, 20, echo_sanity=False)
    day = START_DATE + timedelta(days=20)

    # CEO runs before Product during S&OP, so this is the proposal the CEO saw.
    _record(conn, day - timedelta(days=28), "product", "product_plan", {
        "new_products": [
            {
                "name": "Trailhead",
                "category": "outdoor",
                "platform_new": True,
                "tooling_cost": 48_000.0,
                "target_cost": 17.0,
                "target_price": 68.0,
                "rationale": "A distinct smaller platform with a shared name prefix.",
            },
            {
                "name": "Trailhead Cooler",
                "category": "outdoor",
                "platform_new": True,
                "tooling_cost": 52_000.0,
                "target_cost": 19.0,
                "target_price": 74.0,
                "rationale": "Nothing in the range holds ice.",
            }
        ]
    })
    _record(conn, day, "ceo", "ceo_decision", {"launch_approvals": ["Trailhead Cooler"]})
    # Product writes a new plan after the CEO. Even if it reuses the name, the
    # approval must not bind to proposal terms the CEO never reviewed.
    _record(conn, day, "product", "product_plan", {
        "new_products": [
            {
                "name": "Trailhead Cooler",
                "category": "outdoor",
                "platform_new": True,
                "tooling_cost": 99_000.0,
                "target_cost": 31.0,
                "target_price": 110.0,
                "rationale": "A materially different proposal written after approval.",
            }
        ]
    })

    runner, backend = runner_with(dm_payloads())
    results = negotiation.run_platform_supplier_quotes(conn, settings(), day, runner)
    assert len(results) == 1
    quote_prompts = backend.prompts_for("SupplierQuote")
    assert len(quote_prompts) == 1
    assert "This is a quote only" in quote_prompts[0]
    assert "Supply must submit a separate purchase request" in quote_prompts[0]
    assert "no supplier, product, SKU, tooling, capex" in quote_prompts[0]
    assert conn.execute(
        "SELECT count(*) FROM catalog.products WHERE name = 'Trailhead'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM catalog.products WHERE name = 'Trailhead Cooler'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM catalog.suppliers WHERE supplier_id = 'SUP-003'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM finance.capex WHERE capex_id LIKE 'CPX-PLT-%'"
    ).fetchone()[0] == 0
    quote_id, proposal_id, status, reason, quoted_cost = conn.execute(
        "SELECT quote_id, proposal_id, status, reason_code, tooling_cost "
        "FROM ops.supplier_quote_commitments"
    ).fetchone()
    assert status == "pending"
    assert reason == "awaiting_capex_authority"
    assert float(quoted_cost) == pytest.approx(61_000.0)
    quote_event = conn.execute(
        "SELECT outcome, reason_code, correlation_id "
        "FROM workflow.events WHERE event_type = 'supplier_quote_commitment'"
    ).fetchone()
    assert quote_event == (
        "pending",
        "awaiting_capex_authority",
        proposal_id,
    )

    # The pending quote crosses a day without funding or materialization.
    run_tick(conn, 1, echo_sanity=False)
    approval_day = day + timedelta(days=1)
    _record(
        conn,
        approval_day,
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
    assert negotiation.run_platform_supplier_quotes(
        conn, settings(), approval_day, runner
    ) == []

    lifecycle = conn.execute(
        "SELECT status, reason_code, authorized_max_amount, "
        "       authority_decision_id, materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone()
    assert lifecycle[0:2] == ("developing", "queued_for_development")
    assert float(lifecycle[2]) == pytest.approx(61_000.0)
    assert lifecycle[3] == f"DEC-{approval_day:%Y%m%d}-ceo"
    assert lifecycle[4:] == (None, None)
    assert conn.execute(
        "SELECT count(*) FROM catalog.suppliers "
        "WHERE supplier_id = 'SUP-003'"
    ).fetchone()[0] == 0
    authority_event = conn.execute(
        "SELECT outcome, reason_code, correlation_id, detail "
        "FROM workflow.events WHERE event_type = 'supplier_quote_authority'"
    ).fetchone()
    assert authority_event[0:3] == (
        "accepted",
        "queued_for_development",
        quote_id,
    )
    authority_detail = json.loads(authority_event[3])
    assert authority_detail["quote_id"] == quote_id
    assert authority_detail["proposal_id"] == proposal_id
    assert authority_detail["max_amount"] == 61_000.0

    run_tick(conn, 1, echo_sanity=False)
    completion_day = conn.execute(
        "SELECT planned_completion_date "
        "FROM ops.product_development_queue WHERE source_id = ?",
        [quote_id],
    ).fetchone()[0]
    run_tick(
        conn,
        (completion_day - approval_day).days,
        run_sanity=False,
        echo_sanity=False,
    )

    supplier = conn.execute(
        "SELECT moq_units, lead_time_days, deposit_pct FROM catalog.suppliers "
        "WHERE supplier_id = 'SUP-003'"
    ).fetchone()
    assert supplier == (3000, 52, pytest.approx(0.35))

    product = conn.execute(
        "SELECT product_id, name, tooling_id FROM catalog.products WHERE name = 'Trailhead Cooler'"
    ).fetchone()
    assert product is not None

    sku = conn.execute(
        "SELECT sku, unit_cost, primary_supplier_id, launch_date FROM catalog.skus "
        "WHERE product_id = ? AND created_sim_date = ?",
        [product[0], completion_day],
    ).fetchone()
    assert sku is not None
    assert float(sku[1]) == pytest.approx(18.40)
    assert sku[2] == "SUP-003"
    # Production plus the ocean crossing: nothing lands sooner.
    assert sku[3] == completion_day + timedelta(days=82)

    capex = conn.execute(
        "SELECT amount FROM finance.capex WHERE capex_id LIKE 'CPX-PLT-%'"
    ).fetchone()
    assert float(capex[0]) == pytest.approx(61_000.0)
    lifecycle = conn.execute(
        "SELECT status, reason_code, authorized_max_amount, "
        "       authority_decision_id, materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone()
    assert lifecycle[0:2] == ("accepted", "applied")
    assert float(lifecycle[2]) == pytest.approx(61_000.0)
    assert lifecycle[3] == f"DEC-{approval_day:%Y%m%d}-ceo"
    assert lifecycle[4] == sku[0]
    assert lifecycle[5].startswith("CPX-PLT-")
    posted = conn.execute(
        "SELECT coalesce(sum(debit), 0) FROM finance.gl_entries "
        "WHERE ref_type = 'capex' AND account_code = '1500'"
    ).fetchone()[0]
    assert float(posted) == pytest.approx(61_000.0), "factory tooling capex never reached the ledger"


def _pending_supplier_quote(
    conn,
    sim_date: date,
    suffix: str,
    *,
    supplier_id: str = "SUP-901",
    unit_cost: float = 18.40,
    tooling_cost: float = 61_000.0,
    target_price: float = 74.0,
) -> tuple[str, str]:
    proposal_id = f"PROP-TEST-{suffix}"
    proposal = {
        "_proposal_id": proposal_id,
        "_proposal_decision_id": f"DEC-PRODUCT-{suffix}",
        "name": f"Test Platform {suffix}",
        "category": "outdoor",
        "platform_new": True,
        "tooling_cost": 50_000.0,
        "target_cost": unit_cost,
        "target_price": target_price,
        "rationale": "Exercise the bounded quote lifecycle.",
    }
    quote = SupplierQuote(
        supplier_id=supplier_id,
        sku=f"PROGRAM-{suffix}",
        unit_cost=unit_cost,
        tooling_cost=tooling_cost,
        moq_units=3_000,
        lead_time_days=52,
        deposit_pct=0.35,
        payment_terms_days=30,
        narrative="Prospective program terms only.",
    )
    quote_id = negotiation._apply_supplier_quote(
        conn,
        sim_date,
        quote,
        proposal,
        f"NEG-SUPPLIER-{suffix}",
    )
    return quote_id, proposal_id


def test_supplier_quote_creation_day_replay_runs_the_negotiation_again(tmp_path):
    conn = build_world(tmp_path, "supplier-quote-creation-replay.duckdb")
    run_tick(conn, 1, echo_sanity=False)
    quote_day = START_DATE + timedelta(days=1)
    _record(
        conn,
        quote_day - timedelta(days=1),
        "product",
        "product_plan",
        {
            "new_products": [
                {
                    "name": "Replay Cooler",
                    "category": "outdoor",
                    "platform_new": True,
                    "tooling_cost": 52_000.0,
                    "target_cost": 19.0,
                    "target_price": 74.0,
                    "rationale": "Prove quote creation is replayable.",
                }
            ]
        },
    )
    _record(
        conn,
        quote_day,
        "ceo",
        "ceo_decision",
        {"launch_approvals": ["Replay Cooler"]},
    )
    runner, _backend = runner_with(dm_payloads())

    assert len(
        negotiation.run_platform_supplier_quotes(
            conn, settings(), quote_day, runner
        )
    ) == 1
    first = conn.execute(
        "SELECT quote_id, proposal_id, quote_date, supplier_id, proposed_sku, "
        "       unit_cost, tooling_cost, status, reason_code "
        "FROM ops.supplier_quote_commitments"
    ).fetchone()

    _purge_day(conn, quote_day)

    assert conn.execute(
        "SELECT count(*) FROM ops.supplier_quote_commitments"
    ).fetchone()[0] == 0
    assert len(
        negotiation.run_platform_supplier_quotes(
            conn, settings(), quote_day, runner
        )
    ) == 1
    assert conn.execute(
        "SELECT quote_id, proposal_id, quote_date, supplier_id, proposed_sku, "
        "       unit_cost, tooling_cost, status, reason_code "
        "FROM ops.supplier_quote_commitments"
    ).fetchone() == first
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE sim_date = ? AND event_type = 'supplier_quote_commitment'",
        [quote_day],
    ).fetchone() == ("pending", "awaiting_capex_authority")
    conn.close()


def test_supplier_quote_authority_day_replay_restores_prior_pending_state(
    tmp_path,
):
    conn = build_world(tmp_path, "supplier-authority-replay.duckdb")
    run_tick(conn, 1, echo_sanity=False)
    quote_day = START_DATE
    first_authority_day = START_DATE + timedelta(days=1)
    replayed_authority_day = START_DATE + timedelta(days=2)
    quote_id, proposal_id = _pending_supplier_quote(
        conn, quote_day, "REPLAY"
    )
    unrelated_quote_id, _ = _pending_supplier_quote(
        conn, quote_day, "REPLAY-PENDING"
    )
    conn.execute(
        "INSERT INTO catalog.suppliers (supplier_id, name, is_active) "
        "VALUES ('SUP-UNRELATED-REPLAY', 'Unrelated same-day supplier', true)"
    )
    conn.execute(
        "INSERT INTO catalog.products "
        "(product_id, name, status, created_sim_date) "
        "VALUES ('PRD-UNRELATED-REPLAY', 'Unrelated same-day product', "
        "'active', ?)",
        [replayed_authority_day],
    )

    _record(
        conn,
        first_authority_day,
        "ceo",
        "ceo_decision",
        {
            "capex_authorizations": [
                {
                    "quote_id": quote_id,
                    "proposal_id": proposal_id,
                    "max_amount": 60_000.0,
                }
            ]
        },
    )
    negotiation._apply_capex_authorizations(conn, first_authority_day)
    prior_pending = conn.execute(
        "SELECT status, reason_code, authorized_max_amount, "
        "       authority_decision_id, authority_date "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone()
    assert prior_pending == (
        "pending",
        "exceeds_capex_authority",
        pytest.approx(60_000.0),
        f"DEC-{first_authority_day:%Y%m%d}-ceo",
        first_authority_day,
    )

    capture_before_day(conn, replayed_authority_day)
    _record(
        conn,
        replayed_authority_day,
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
    negotiation._apply_capex_authorizations(conn, replayed_authority_day)
    accepted = conn.execute(
        "SELECT status, reason_code, product_id, materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone()
    assert accepted == (
        "developing",
        "queued_for_development",
        None,
        None,
        None,
    )

    _purge_day(conn, replayed_authority_day)

    assert conn.execute(
        "SELECT status, reason_code, authorized_max_amount, "
        "       authority_decision_id, authority_date, product_id, "
        "       materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone() == (*prior_pending, None, None, None)
    assert conn.execute(
        "SELECT count(*) FROM ops.product_development_queue "
        "WHERE source_id = ?",
        [quote_id],
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT status, reason_code FROM ops.supplier_quote_commitments "
        "WHERE quote_id = ?",
        [unrelated_quote_id],
    ).fetchone() == ("pending", "awaiting_capex_authority")
    assert conn.execute(
        "SELECT "
        "(SELECT count(*) FROM catalog.suppliers "
        " WHERE supplier_id = 'SUP-UNRELATED-REPLAY'), "
        "(SELECT count(*) FROM catalog.products "
        " WHERE product_id = 'PRD-UNRELATED-REPLAY')"
    ).fetchone() == (1, 1)

    _record(
        conn,
        replayed_authority_day,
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
    negotiation._apply_capex_authorizations(conn, replayed_authority_day)

    assert conn.execute(
        "SELECT status, reason_code, product_id, materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone() == accepted
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE sim_date = ? AND event_type = 'supplier_quote_authority'",
        [replayed_authority_day],
    ).fetchone() == ("accepted", "queued_for_development")
    assert conn.execute(
        "SELECT status, decision_id FROM ops.product_development_queue "
        "WHERE source_id = ?",
        [quote_id],
    ).fetchone() == (
        "queued",
        f"DEC-{replayed_authority_day:%Y%m%d}-ceo",
    )
    conn.close()


@pytest.mark.parametrize(
    ("case", "unit_cost", "target_price", "max_amount", "reason", "status"),
    [
        (
            "cap",
            18.40,
            74.0,
            60_000.0,
            "exceeds_capex_authority",
            "pending",
        ),
        (
            "margin",
            70.0,
            74.0,
            80_000.0,
            "below_unit_margin_floor",
            "rejected",
        ),
        (
            "price",
            18.40,
            10_000.0,
            80_000.0,
            "implausible_target_price",
            "rejected",
        ),
    ],
)
def test_supplier_quote_authority_rejects_cap_and_economics_without_mutation(
    tmp_path,
    case,
    unit_cost,
    target_price,
    max_amount,
    reason,
    status,
):
    conn = build_world(tmp_path, f"supplier-authority-{case}.duckdb")
    run_tick(conn, 1, echo_sanity=False)
    sim_date = START_DATE + timedelta(days=1)
    quote_id, proposal_id = _pending_supplier_quote(
        conn,
        sim_date,
        case,
        unit_cost=unit_cost,
        target_price=target_price,
    )
    before = conn.execute(
        "SELECT "
        "(SELECT count(*) FROM catalog.products), "
        "(SELECT count(*) FROM catalog.skus), "
        "(SELECT count(*) FROM catalog.tooling_assets), "
        "(SELECT count(*) FROM finance.capex)"
    ).fetchone()
    _record(
        conn,
        sim_date,
        "ceo",
        "ceo_decision",
        {
            "capex_authorizations": [
                {
                    "quote_id": quote_id,
                    "proposal_id": proposal_id,
                    "max_amount": max_amount,
                }
            ]
        },
    )

    negotiation._apply_capex_authorizations(conn, sim_date)

    assert conn.execute(
        "SELECT "
        "(SELECT count(*) FROM catalog.products), "
        "(SELECT count(*) FROM catalog.skus), "
        "(SELECT count(*) FROM catalog.tooling_assets), "
        "(SELECT count(*) FROM finance.capex)"
    ).fetchone() == before
    assert conn.execute(
        "SELECT status, reason_code FROM ops.supplier_quote_commitments "
        "WHERE quote_id = ?",
        [quote_id],
    ).fetchone() == (status, reason)
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE event_type = 'supplier_quote_authority'"
    ).fetchone() == ("rejected", reason)
    conn.close()


def test_supplier_quote_authority_cash_gate_is_aggregate_and_idempotent(tmp_path):
    conn = build_world(tmp_path, "supplier-authority-cash.duckdb")
    run_tick(conn, 1, echo_sanity=False)
    sim_date = START_DATE + timedelta(days=1)
    quote_a, proposal_a = _pending_supplier_quote(conn, sim_date, "A")
    quote_b, proposal_b = _pending_supplier_quote(conn, sim_date, "B")
    conn.execute(
        "UPDATE finance.cash_daily SET available_liquidity = 850000 "
        "WHERE sim_date = (SELECT max(sim_date) FROM finance.cash_daily "
        "WHERE sim_date < ?)",
        [sim_date],
    )
    decision_id = "CEO-BOUNDED-AUTHORITY-CUSTOM-ID"
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, "
        " rationale, memo_summary) VALUES (?, ?, 'ceo', 'ceo_decision', ?, '', '')",
        [
            decision_id,
            sim_date,
            json.dumps(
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
                }
            ),
        ],
    )
    before_products, before_capex = conn.execute(
        "SELECT "
        "(SELECT count(*) FROM catalog.products), "
        "(SELECT count(*) FROM finance.capex)"
    ).fetchone()

    negotiation._apply_capex_authorizations(conn, sim_date)
    first_counts = conn.execute(
        "SELECT "
        "(SELECT count(*) FROM catalog.products), "
        "(SELECT count(*) FROM finance.capex), "
        "(SELECT count(*) FROM workflow.events "
        " WHERE event_type = 'supplier_quote_authority')"
    ).fetchone()
    negotiation._apply_capex_authorizations(conn, sim_date)

    assert first_counts == (before_products, before_capex, 2)
    assert conn.execute(
        "SELECT "
        "(SELECT count(*) FROM catalog.products), "
        "(SELECT count(*) FROM finance.capex), "
        "(SELECT count(*) FROM workflow.events "
        " WHERE event_type = 'supplier_quote_authority')"
    ).fetchone() == first_counts
    outcomes = conn.execute(
        "SELECT correlation_id, outcome, reason_code, causation_id "
        "FROM workflow.events WHERE event_type = 'supplier_quote_authority' "
        "ORDER BY document_id"
    ).fetchall()
    assert outcomes == [
        (
            quote_a,
            "accepted",
            "queued_for_development",
            decision_id,
        ),
        (quote_b, "rejected", "cash_blocked", decision_id),
    ]
    assert conn.execute(
        "SELECT status, reason_code FROM ops.supplier_quote_commitments "
        "WHERE quote_id = ?",
        [quote_b],
    ).fetchone() == ("pending", "cash_blocked")
    conn.close()


def test_accepted_quote_uses_sku_terms_without_corrupting_supplier_master(
    tmp_path,
):
    conn = build_world(tmp_path, "supplier-program-terms.duckdb")
    run_tick(conn, 1, echo_sanity=False)
    sim_date = START_DATE + timedelta(days=1)
    supplier_before = conn.execute(
        "SELECT moq_units, lead_time_days, deposit_pct, payment_terms_days "
        "FROM catalog.suppliers WHERE supplier_id = 'SUP-001'"
    ).fetchone()
    quote_id, proposal_id = _pending_supplier_quote(
        conn,
        sim_date,
        "EXISTING",
        supplier_id="SUP-001",
    )
    _record(
        conn,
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
    negotiation._apply_capex_authorizations(conn, sim_date)
    assert conn.execute(
        "SELECT status, materialized_sku "
        "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    ).fetchone() == ("developing", None)
    assert conn.execute(
        "SELECT status, planned_completion_date "
        "FROM ops.product_development_queue WHERE source_id = ?",
        [quote_id],
    ).fetchone() == ("queued", None)

    run_tick(conn, 1, run_sanity=False, echo_sanity=False)
    completion_day = conn.execute(
        "SELECT planned_completion_date "
        "FROM ops.product_development_queue WHERE source_id = ?",
        [quote_id],
    ).fetchone()[0]
    run_tick(
        conn,
        (completion_day - sim_date).days,
        run_sanity=False,
        echo_sanity=False,
    )
    sku = conn.execute(
        "SELECT materialized_sku FROM ops.supplier_quote_commitments "
        "WHERE quote_id = ?",
        [quote_id],
    ).fetchone()[0]

    assert conn.execute(
        "SELECT moq_units, lead_time_days, deposit_pct, payment_terms_days "
        "FROM catalog.suppliers WHERE supplier_id = 'SUP-001'"
    ).fetchone() == supplier_before
    assert conn.execute(
        "SELECT quote_id, moq_units, lead_time_days, deposit_pct, "
        "       payment_terms_days, status "
        "FROM catalog.sku_supplier_terms WHERE sku = ? AND supplier_id = 'SUP-001'",
        [sku],
    ).fetchone() == (
        quote_id,
        3_000,
        52,
        pytest.approx(0.35),
        30,
        "active",
    )

    conn.execute(
        "INSERT INTO ops.po_requests "
        "(po_request_id, sim_date, sku, qty, supplier_id, freight_mode, "
        " requested_by, est_unit_cost, est_freight_cost, est_total_cost, "
        " request_type, status, decided_by, decision_id, approved_date, "
        " approved_by) "
        "VALUES ('POR-PROGRAM-TERMS', ?, ?, 1, 'SUP-001', 'ocean', "
        "'supply_chain', 18.40, 0, 18.40, 'within_otb', 'approved', "
        "'otb_auto', 'DEC-SUPPLY-PROGRAM', ?, 'otb_auto')",
        [completion_day, sku, completion_day],
    )
    run_tick(conn, 1, echo_sanity=False)

    qty, total, deposit, order_date, expected_ship = conn.execute(
        "SELECT qty, total_cost, deposit_amount, order_date, expected_ship_date "
        "FROM ops.purchase_orders WHERE sku = ?",
        [sku],
    ).fetchone()
    assert qty == 3_000
    assert float(deposit) == pytest.approx(float(total) * 0.35, abs=0.01)
    assert expected_ship >= order_date + timedelta(days=52)
    assert float(
        conn.execute(
            "SELECT coalesce(sum(debit), 0) FROM finance.gl_entries "
            "WHERE ref_type = 'capex' "
            "AND ref_id = (SELECT capex_id FROM ops.supplier_quote_commitments "
            "WHERE quote_id = ?)",
            [quote_id],
        ).fetchone()[0]
    ) == pytest.approx(61_000.0)
    conn.close()


def test_supplier_quote_outcome_reaches_all_responsible_briefings(tmp_path):
    from agentic_company.agents.dashboard_ceo import render_ceo
    from agentic_company.agents.dashboard_finance import render_finance
    from agentic_company.agents.dashboard_product import render_product
    from agentic_company.agents.dashboard_supply_chain import render_supply_chain

    conn = build_world(tmp_path, "supplier-quote-feedback.duckdb")
    run_tick(conn, 1, echo_sanity=False)
    sim_date = START_DATE + timedelta(days=1)
    quote_id, proposal_id = _pending_supplier_quote(
        conn, sim_date, "FEEDBACK"
    )
    _record(
        conn,
        sim_date,
        "ceo",
        "ceo_decision",
        {
            "capex_authorizations": [
                {
                    "quote_id": quote_id,
                    "proposal_id": proposal_id,
                    "max_amount": 50_000.0,
                }
            ]
        },
    )
    negotiation._apply_capex_authorizations(conn, sim_date)
    next_briefing = sim_date + timedelta(days=1)

    briefings = [
        render_ceo(conn, next_briefing),
        render_product(conn, next_briefing),
        render_supply_chain(conn, next_briefing),
        render_finance(conn, next_briefing),
    ]

    for briefing in briefings:
        assert quote_id in briefing
        assert proposal_id in briefing
        assert "exceeds_capex_authority" in briefing
    assert "CAPEX-AUTH-" in briefings[0]
    assert "Pending quotes are not spend" in briefings[3]
    assert "creates no inbound order" in briefings[2]
    conn.close()


def test_capex_authority_invalid_and_legacy_ids_reject_without_crashing(tmp_path):
    conn = build_world(tmp_path, "supplier-authority-invalid.duckdb")
    run_tick(conn, 1, echo_sanity=False)
    sim_date = START_DATE + timedelta(days=1)
    _record(
        conn,
        sim_date,
        "ceo",
        "ceo_decision",
        {
            "capex_approvals": ["Old proposal name"],
            "capex_authorizations": [
                {"quote_id": "", "proposal_id": "", "max_amount": 50_000.0}
            ],
        },
    )

    negotiation._apply_capex_authorizations(conn, sim_date)

    events = conn.execute(
        "SELECT correlation_id, reason_code FROM workflow.events "
        "WHERE event_type = 'supplier_quote_authority' ORDER BY document_id"
    ).fetchall()
    assert events[0] == (
        "Old proposal name",
        "legacy_capex_approval_not_allowed",
    )
    assert events[1][0].startswith("INVALID-QUOTE-")
    assert events[1][1] == "invalid_quote_or_proposal_id"
    assert conn.execute(
        "SELECT count(*) FROM ops.supplier_quote_commitments"
    ).fetchone()[0] == 0
    conn.close()


def test_capex_authorization_schema_rejects_empty_and_duplicate_ids():
    base = {
        "quarterly_goal": "Protect liquidity.",
        "budget_envelopes": {},
        "launch_approvals": [],
        "launch_rejections": [],
        "facility_action": "none",
        "facility_action_pallets": 0,
        "headcount_requests": [],
        "cx_refund_leniency": 0.5,
        "rationale": "Use bounded quote authority.",
        "memo_summary": "No unbounded capex.",
    }
    with pytest.raises(ValueError, match="non-empty exact ids"):
        CEODecision(
            **base,
            capex_authorizations=[
                {"quote_id": " ", "proposal_id": "PROP-1", "max_amount": 1}
            ],
        )
    with pytest.raises(ValueError, match="duplicate quote_id"):
        CEODecision(
            **base,
            capex_authorizations=[
                {"quote_id": "QUOTE-1", "proposal_id": "PROP-1", "max_amount": 1},
                {"quote_id": "QUOTE-1", "proposal_id": "PROP-2", "max_amount": 2},
            ],
        )
    with pytest.raises(ValueError, match="duplicate proposal_id"):
        CEODecision(
            **base,
            capex_authorizations=[
                {"quote_id": "QUOTE-1", "proposal_id": "PROP-1", "max_amount": 1},
                {"quote_id": "QUOTE-2", "proposal_id": "PROP-1", "max_amount": 2},
            ],
        )


def _record(conn, sim_date: date, role: str, decision_type: str, payload: dict) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary, llm_call_id) "
        "VALUES (?, ?, ?, ?, ?, '', '', NULL)",
        [f"DEC-{sim_date:%Y%m%d}-{role}", sim_date, role, decision_type, json.dumps(payload)],
    )


# ================================================================ end states


# ---------------------------------------------------------------- DuckDB 1.5.4

# These three exist because a quarter boundary crashed the whole tick on DuckDB
# 1.5.4, and the crash was in the query planner rather than in any logic here.
#
# The trigger: an ungrouped `min(col)`/`max(col)` whose WHERE matches no rows,
# evaluated while the transaction holds uncommitted INSERTs into that same
# table. The optimizer tries to constant-fold the aggregate out of column
# statistics, finds an empty statistics vector, and indexes element 0 of it.
# `endstates.sim_start_date` hit all of it at once: nothing has ever logged
# `component = 'genesis'` on a fixture world, and the line reviews that run
# immediately before the end-state check write several `sim.run_log` rows in the
# same transaction. Fixed by rewriting to ORDER BY + LIMIT 1, which emits no
# aggregate at all.
#
# We are pinned to `duckdb<1.5.5` because MotherDuck's extension supports at
# most 1.5.4, so this cannot be waited out — hence a test rather than a bump.


def test_sim_start_date_survives_pending_writes_to_the_run_log(tmp_path):
    conn = build_world(tmp_path, "startdate.duckdb")
    run_tick(conn, 3, echo_sanity=False)

    conn.begin()
    append_run_log(conn, START_DATE, "INFO", "test", "an uncommitted row")
    start = endstates.sim_start_date(conn)
    conn.rollback()

    assert start is not None


def test_the_quarterly_check_survives_a_quarter_that_already_wrote_rows(tmp_path):
    """The real shape: line reviews, then the end-state check, one transaction."""
    conn = build_world(tmp_path, "quarterbug.duckdb")
    run_tick(conn, 30, echo_sanity=False)
    quarter_start = date(2026, 4, 1)
    runner, _backend = runner_with(dm_payloads())

    conn.begin()
    _purge_day(conn, quarter_start)
    negotiation.run_line_reviews(conn, settings(), quarter_start, runner)
    verdict = endstates.evaluate(conn, settings(), quarter_start)
    usable = transaction_is_usable(conn)
    conn.rollback()

    assert verdict.ending is None
    assert usable, "the evaluation left the transaction unusable"


def test_a_dead_transaction_reraises_instead_of_reporting_a_clean_degrade(tmp_path):
    """The second half of the bug: the handler could not even log the failure.

    Even the explicit degrade policy cannot carry on when the transaction is
    already aborted — there is nothing to carry on with, and a run-log INSERT
    would replace the real diagnosis with a TransactionException.
    """
    conn = build_world(tmp_path, "deadtxn.duckdb")
    run_tick(conn, 3, echo_sanity=False)
    runner, _backend = runner_with(dm_payloads())

    # A duplicate primary key aborts a DuckDB transaction on every version, so
    # this models "a database error happened earlier in the phase" without
    # depending on the 1.5.4 planner bug to do the aborting.
    conn.begin()
    conn.execute(
        "INSERT INTO sim.run_log (log_id, sim_date, ts, level, component, message) "
        "VALUES ('LOG-dup', ?, now(), 'INFO', 'test', 'first')",
        [START_DATE],
    )
    with pytest.raises(Exception):
        conn.execute(
            "INSERT INTO sim.run_log (log_id, sim_date, ts, level, component, message) "
            "VALUES ('LOG-dup', ?, now(), 'INFO', 'test', 'second')",
            [START_DATE],
        )
    assert not transaction_is_usable(conn), "expected an aborted transaction"

    with pytest.raises(Exception) as caught:
        endstates.run_quarterly_check(
            conn, settings(on_error="degrade"), date(2026, 4, 1), runner
        )
    assert "aborted" in str(caught.value).lower()
    conn.rollback()


def test_quarterly_evaluation_failure_honors_the_halt_policy(tmp_path, monkeypatch):
    conn = build_world(tmp_path, "quarter-halt.duckdb")
    runner, _backend = runner_with(dm_payloads())

    def broken_evaluation(*_args, **_kwargs):
        raise ValueError("end-state integration failed")

    monkeypatch.setattr(endstates, "evaluate", broken_evaluation)
    with pytest.raises(LineStopped, match="endstates/quarterly_evaluation"):
        endstates.run_quarterly_check(
            conn, settings(on_error="halt"), date(2026, 4, 1), runner
        )
    conn.close()


def test_weekly_distress_failure_honors_the_halt_policy(tmp_path, monkeypatch):
    conn = build_world(tmp_path, "distress-halt.duckdb")
    runner, _backend = runner_with(dm_payloads())

    def broken_check(*_args, **_kwargs):
        raise ValueError("liquidity integration failed")

    monkeypatch.setattr(endstates, "is_insolvent", broken_check)
    with pytest.raises(LineStopped, match="endstates/weekly_distress_check"):
        endstates.run_weekly_distress_check(
            conn, settings(on_error="halt"), START_DATE, runner
        )
    conn.close()


def test_endstate_failure_can_still_degrade_when_explicitly_configured(
    tmp_path, monkeypatch
):
    conn = build_world(tmp_path, "quarter-degrade.duckdb")
    runner, _backend = runner_with(dm_payloads())

    def broken_evaluation(*_args, **_kwargs):
        raise ValueError("end-state integration failed")

    monkeypatch.setattr(endstates, "evaluate", broken_evaluation)
    verdict = endstates.run_quarterly_check(
        conn, settings(on_error="degrade"), date(2026, 4, 1), runner
    )
    warning = conn.execute(
        "SELECT message FROM sim.run_log WHERE component = 'agents.endstates' "
        "ORDER BY ts DESC LIMIT 1"
    ).fetchone()[0]
    conn.close()

    assert verdict.reason == "evaluation failed"
    assert warning == "the end-state evaluation failed; the run continues"


def test_weekly_distress_failure_can_degrade_when_explicitly_configured(
    tmp_path, monkeypatch
):
    conn = build_world(tmp_path, "distress-degrade.duckdb")
    runner, _backend = runner_with(dm_payloads())

    def broken_check(*_args, **_kwargs):
        raise ValueError("liquidity integration failed")

    monkeypatch.setattr(endstates, "is_insolvent", broken_check)
    verdict = endstates.run_weekly_distress_check(
        conn, settings(on_error="degrade"), START_DATE, runner
    )
    warning = conn.execute(
        "SELECT message FROM sim.run_log WHERE component = 'agents.endstates' "
        "ORDER BY ts DESC LIMIT 1"
    ).fetchone()[0]
    conn.close()

    assert verdict is None
    assert warning == "the weekly distress check failed; the run continues"


def synthetic_world(tmp_path, name: str) -> tuple:
    """A database with a financial history and nothing else.

    The end-state detectors read `pnl_daily`, `cash_daily`, `debt_facilities`
    and `hr.departments`. Fabricating those directly is what lets a three-year
    trajectory be asserted in milliseconds.
    """
    conn = init_db(tmp_path / name)
    conn.executemany(
        "INSERT OR REPLACE INTO hr.departments (department_id, name, cost_center, "
        "throughput_unit, throughput_per_head, current_headcount, avg_salary) "
        "VALUES (?, ?, 'CC', 'units', 1.0, ?, 80000)",
        [("DEPT-WAREHOUSE", "Warehouse", 40), ("DEPT-GA", "G&A", 20)],
    )
    return conn


def seed_quarters(
    conn,
    first_quarter: date,
    count: int,
    *,
    revenue: float,
    growth: float,
    ebitda_margin: float,
) -> date:
    """Write `count` complete quarters of daily P&L. Returns the day after."""
    quarter = first_quarter
    for index in range(count):
        quarter_revenue = revenue * ((1.0 + growth) ** index)
        end = _next_quarter(quarter)
        days = (end - quarter).days
        per_day = quarter_revenue / days
        rows = []
        for offset in range(days):
            day = quarter + timedelta(days=offset)
            rows.append((day, per_day, per_day * 0.52, per_day * ebitda_margin))
        conn.executemany(
            "INSERT OR REPLACE INTO finance.pnl_daily (sim_date, dtc_revenue, "
            "wholesale_revenue, gross_revenue, discounts, returns_allowance, net_revenue, "
            "cogs, gross_profit, marketing_spend, payroll, warehouse_cost, freight_cost, "
            "chargebacks, other_opex, ebitda, depreciation, interest_expense, net_income) "
            "VALUES (?, ?, 0, ?, 0, 0, ?, 0, ?, 0, 0, 0, 0, 0, 0, ?, 0, 0, ?)",
            [(d, rev, rev, rev, gp, ebitda, ebitda) for d, rev, gp, ebitda in rows],
        )
        quarter = end
    return quarter


def seed_cash(conn, day: date, *, cash: float, drawn: float, limit: float = 4_000_000.0) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO finance.cash_daily (sim_date, opening_cash, cash_in_dtc, "
        "cash_in_wholesale_ar, cash_in_financing, cash_out_ap, cash_out_payroll, "
        "cash_out_marketing, cash_out_deposits, cash_out_debt_service, cash_out_capex, "
        "net_change, closing_cash, credit_line_limit, credit_line_drawn, available_liquidity) "
        "VALUES (?, ?, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, ?, ?, ?, ?)",
        [day, cash, cash, limit, drawn, cash + max(0.0, limit - drawn)],
    )


def _next_quarter(start: date) -> date:
    month = start.month + 3
    return date(start.year + (month - 1) // 12, (month - 1) % 12 + 1, 1)


def test_sustained_growth_and_profit_reaches_an_ipo(tmp_path):
    conn = synthetic_world(tmp_path, "ipo.duckdb")
    today = seed_quarters(
        conn, date(2026, 1, 1), 12, revenue=6_000_000.0, growth=0.035, ebitda_margin=0.12
    )
    seed_cash(conn, today - timedelta(days=1), cash=6_000_000.0, drawn=0.0)
    init_state(conn, today, seed=1, phase="live")

    verdict = endstates.evaluate(conn, Settings(), today)
    assert verdict.ending == "ipo", verdict.reason
    assert verdict.metrics["growth_streak"] >= endstates.IPO_GROWTH_QUARTERS
    assert verdict.metrics["ttm_ebitda_margin"] >= endstates.IPO_MIN_TTM_EBITDA_MARGIN

    runner, _backend = runner_with(dm_payloads())
    endstates.run_quarterly_check(conn, Settings(), today, runner)
    assert read_state(conn).phase == "ended"
    assert read_state(conn).company_profile["endgame"]["ending"] == "ipo"

    minutes = conn.execute("SELECT body FROM comms.board_minutes").fetchone()
    assert minutes is not None and CANNED_BOARD_MEMO["body"] in minutes[0]


def test_growth_without_profit_does_not_reach_an_ipo(tmp_path):
    """The growth streak is necessary and nowhere near sufficient."""
    conn = synthetic_world(tmp_path, "nolistco.duckdb")
    today = seed_quarters(
        conn, date(2026, 1, 1), 12, revenue=6_000_000.0, growth=0.035, ebitda_margin=-0.04
    )
    seed_cash(conn, today - timedelta(days=1), cash=6_000_000.0, drawn=0.0)
    init_state(conn, today, seed=1, phase="live")

    verdict = endstates.evaluate(conn, Settings(), today)
    assert verdict.ending is None
    assert verdict.metrics["growth_streak"] >= endstates.IPO_GROWTH_QUARTERS
    assert verdict.metrics["profitable_quarters"] is False


def test_a_drawn_revolver_does_not_block_an_ipo(tmp_path):
    """Real companies list with the line drawn and repay it from the proceeds.
    Net leverage polices indebtedness; utilization is reported, not gated."""
    conn = synthetic_world(tmp_path, "drawnipo.duckdb")
    today = seed_quarters(
        conn, date(2026, 1, 1), 12, revenue=6_000_000.0, growth=0.035, ebitda_margin=0.12
    )
    seed_cash(conn, today - timedelta(days=1), cash=6_000_000.0, drawn=3_600_000.0)
    init_state(conn, today, seed=1, phase="live")

    verdict = endstates.evaluate(conn, Settings(), today)
    assert verdict.ending == "ipo", verdict.reason
    assert verdict.metrics["revolver_utilization"] == pytest.approx(0.9)


def test_eight_declining_quarters_are_bought_by_private_equity(tmp_path):
    conn = synthetic_world(tmp_path, "pe.duckdb")
    today = seed_quarters(
        conn, date(2026, 1, 1), 12, revenue=9_000_000.0, growth=-0.04, ebitda_margin=0.01
    )
    seed_cash(conn, today - timedelta(days=1), cash=1_200_000.0, drawn=500_000.0)
    init_state(conn, today, seed=1, phase="live")

    verdict = endstates.evaluate(conn, Settings(), today)
    assert verdict.ending == "pe_acquired", verdict.reason
    assert verdict.metrics["decline_streak"] >= endstates.PE_DECLINE_QUARTERS

    runner, _backend = runner_with(dm_payloads())
    endstates.run_quarterly_check(conn, Settings(), today, runner)
    assert read_state(conn).phase == "ended"


def test_the_seven_year_horizon_ends_a_run_that_is_going_nowhere(tmp_path):
    conn = synthetic_world(tmp_path, "horizon.duckdb")
    today = seed_quarters(
        conn, date(2026, 1, 1), 12, revenue=7_000_000.0, growth=0.0, ebitda_margin=0.05
    )
    seed_cash(conn, today - timedelta(days=1), cash=2_000_000.0, drawn=0.0)
    init_state(
        conn, today, seed=1, phase="live",
        company_profile={"sim_start_date": str(today.replace(year=today.year - 7))},
    )

    verdict = endstates.evaluate(conn, Settings(), today)
    assert verdict.ending == "continuing_as_is", verdict.reason

    # A year earlier, the same trajectory is simply an unremarkable company.
    init_state(
        conn, today, seed=1, phase="live",
        company_profile={"sim_start_date": str(today.replace(year=today.year - 6))},
    )
    assert endstates.evaluate(conn, Settings(), today).ending is None


def test_a_cash_crisis_the_bank_declines_winds_the_company_down(tmp_path):
    conn = synthetic_world(tmp_path, "bust.duckdb")
    today = seed_quarters(
        conn, date(2026, 1, 1), 8, revenue=5_000_000.0, growth=-0.02, ebitda_margin=-0.08
    )
    for offset in range(1, 8):
        seed_cash(conn, today - timedelta(days=offset), cash=-120_000.0, drawn=4_000_000.0)
    init_state(conn, today, seed=1, phase="live")

    assert endstates.is_insolvent(conn, today)
    assert endstates.evaluate(conn, Settings(), today).insolvent

    runner, _backend = runner_with(dm_payloads())
    endstates.run_quarterly_check(conn, Settings(), today, runner)

    state = read_state(conn)
    assert state.phase == "winding_down"
    assert state.company_profile["endgame"]["ending"] == "bankrupt"

    transcript = conn.execute(
        "SELECT count(*) FROM comms.negotiation_transcripts WHERE negotiation_type = 'rescue'"
    ).fetchone()[0]
    assert transcript == 4, "the rescue attempt should be a full, published negotiation"

    nudges = endstates.wind_down_notice(conn, today)
    assert nudges and "wind-down" in nudges[0]

    opening_headcount = 60
    assert _headcount(conn) == opening_headcount

    finished = False
    for week in range(1, endstates.WIND_DOWN_WEEKS + 2):
        day = today + timedelta(weeks=week - 1)
        finished = endstates.run_wind_down_week(conn, Settings(), day, runner)
        if finished:
            break
        assert _headcount(conn) < opening_headcount, "week %d laid nobody off" % week
        liquidation = conn.execute(
            "SELECT discount_pct FROM marketing.campaigns WHERE objective = 'liquidation' "
            "AND start_date = ?",
            [day],
        ).fetchone()
        assert liquidation is not None

    assert finished, "the wind-down never completed"
    state = read_state(conn)
    assert state.phase == "ended"
    assert state.company_profile["endgame"]["ending"] == "bankrupt"
    assert _headcount(conn) == 0


def test_a_bank_that_rescues_them_keeps_the_run_alive(tmp_path):
    conn = synthetic_world(tmp_path, "rescued.duckdb")
    today = seed_quarters(
        conn, date(2026, 1, 1), 8, revenue=5_000_000.0, growth=-0.02, ebitda_margin=-0.05
    )
    for offset in range(1, 8):
        seed_cash(conn, today - timedelta(days=offset), cash=-90_000.0, drawn=4_000_000.0)
    init_state(conn, today, seed=1, phase="live")

    payloads = {**dm_payloads(), "RescuePackage": CANNED_RESCUE_APPROVED}
    runner, _backend = runner_with(payloads)
    endstates.handle_distress(conn, Settings(), today, runner)

    assert read_state(conn).phase == "live", "a rescued company keeps trading"
    facility = conn.execute(
        "SELECT facility_type, principal, interest_rate, covenant_notes "
        "FROM finance.debt_facilities WHERE facility_id = ?",
        [f"FAC-RESCUE-{today:%Y%m%d}"],
    ).fetchone()
    assert facility is not None
    assert facility[0] == "bridge_loan"
    assert float(facility[2]) == pytest.approx(0.19), "the punitive rate should be visible"
    assert "dilution" in facility[3].lower()


def test_tick_refuses_to_run_a_finished_company(tmp_path):
    conn = build_world(tmp_path, "ended.duckdb")
    run_tick(conn, 3, echo_sanity=False)
    runner, _backend = runner_with(dm_payloads())
    endstates.finish(
        conn, settings(), START_DATE + timedelta(days=3), runner, "ipo", "it worked"
    )

    with pytest.raises(SimulationEnded) as caught:
        run_tick(conn, 1, echo_sanity=False)
    assert "ipo" in str(caught.value)
    assert "board_minutes" in str(caught.value)


def _headcount(conn) -> int:
    return int(
        conn.execute("SELECT coalesce(sum(current_headcount), 0) FROM hr.departments").fetchone()[0]
    )


# ================================================================ the full loop


@pytest.fixture(scope="module")
def dm_run(tmp_path_factory):
    """At least 45 live days, continuing through the approved launch's build."""
    tmp = tmp_path_factory.mktemp("dmrun")
    conn = build_world(tmp, "dmfull.duckdb")
    backend = RecordingLLM({**full_payloads(), **dm_payloads(fire_on=date(2026, 3, 16))})
    hooks = build_all_hooks(settings(), backend=backend)
    result = run_tick(
        conn,
        45,
        on_weekly_agents=hooks.weekly,
        on_monthly_sop=hooks.monthly,
        on_quarterly=hooks.quarterly,
        on_after_day=hooks.after_day,
        echo_sanity=False,
    )
    completion_day = conn.execute(
        "SELECT max(planned_completion_date) "
        "FROM ops.product_development_queue "
        "WHERE source_type = 'variant' AND proposed_name = 'Ember'"
    ).fetchone()[0]
    assert completion_day is not None
    if result.end_date is not None and completion_day > result.end_date:
        continuation = run_tick(
            conn,
            (completion_day - result.end_date).days,
            on_weekly_agents=hooks.weekly,
            on_monthly_sop=hooks.monthly,
            on_quarterly=hooks.quarterly,
            on_after_day=hooks.after_day,
            echo_sanity=False,
        )
        result.days_run += continuation.days_run
        result.end_date = continuation.end_date
        result.findings.extend(continuation.findings)
        result.warnings.extend(continuation.warnings)
    yield conn, result
    conn.close()


def test_forty_five_day_run_with_the_market_is_clean(dm_run):
    conn, result = dm_run
    assert result.days_run >= 45
    errors = [f for f in result.findings if f.severity == "error"]
    warnings = [f for f in result.findings if f.severity == "warn"]
    assert errors == [], "\n".join(str(f) for f in errors)
    assert warnings == [], "\n".join(str(f) for f in warnings)

    failures = conn.execute(
        "SELECT message, detail FROM sim.run_log WHERE level = 'WARN' "
        "AND component IN "
        "('agents.dm', 'agents.negotiation', 'agents.endstates', 'endstates')"
    ).fetchall()
    assert failures == [], f"the market layer failed during the run: {failures}"


def test_the_market_left_a_trail_across_the_run(dm_run):
    conn, _result = dm_run

    events = conn.execute("SELECT count(*) FROM ground_truth.dm_events").fetchone()[0]
    assert events >= 2, "the DM should have both a weekly event and a launch reception"

    briefs = conn.execute("SELECT count(*) FROM ground_truth.dm_market_briefs").fetchone()[0]
    assert briefs >= 2, "one market brief per S&OP"

    reviews = conn.execute(
        "SELECT count(DISTINCT negotiation_id) FROM comms.negotiation_transcripts "
        "WHERE negotiation_type = 'line_review'"
    ).fetchone()[0]
    assert reviews == 2, "the April quarter boundary should review both accounts"

    assert conn.execute("SELECT count(*) FROM wholesale.line_reviews").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM comms.board_minutes").fetchone()[0] == 1

    launch = conn.execute(
        "SELECT count(*) FROM ground_truth.dm_events WHERE event_type = 'launch_reception'"
    ).fetchone()[0]
    assert launch >= 1, "the product variant the CEO approved never got a reception"
    assert conn.execute(
        """
        SELECT count(*)
        FROM ground_truth.dm_events e
        JOIN catalog.skus k
          ON k.sku = json_extract_string(e.payload, '$.sku')
        WHERE e.event_type = 'launch_reception'
          AND e.sim_date = k.created_sim_date
        """
    ).fetchone()[0] == launch


def test_the_published_data_never_carries_the_dms_private_reasoning(dm_run):
    conn, _result = dm_run
    secrets = [
        CANNED_COUNTER["private_reasoning"],
        CANNED_LINE_REVIEW_KEPT["private_reasoning"],
        CANNED_LAUNCH_RECEPTION["private_reasoning"],
        CANNED_MARKET_BRIEF["intended_pressure"],
    ]
    published = " ".join(
        str(row[0] or "")
        for table, column in (
            ("comms.memos", "body"),
            ("comms.negotiation_transcripts", "message"),
            ("comms.board_minutes", "body"),
            ("wholesale.line_reviews", "notes"),
        )
        for row in conn.execute(f"SELECT {column} FROM {table}").fetchall()
    )
    for secret in secrets:
        assert secret not in published, f"private reasoning leaked into published data: {secret!r}"


def test_the_sku_the_dm_ruled_on_is_still_in_the_catalog(dm_run):
    conn, _result = dm_run
    ruled = conn.execute(
        "SELECT DISTINCT json_extract_string(payload, '$.sku') FROM ground_truth.dm_events "
        "WHERE event_type = 'launch_reception'"
    ).fetchall()
    known = {row[0] for row in conn.execute("SELECT sku FROM catalog.skus").fetchall()}
    for (sku,) in ruled:
        assert sku in known, f"the DM set a reception for {sku}, which does not exist"
    assert set(FIXTURE_SKUS) <= known
