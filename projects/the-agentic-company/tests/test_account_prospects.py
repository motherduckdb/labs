from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta

import pytest
from test_agents import FakeLLM, full_payloads, settings

from agentic_company.action_surface import _phase_findings
from agentic_company.action_surface_tracking import extract_attempts
from agentic_company.agents import build_all_hooks, dm, negotiation
from agentic_company.agents.base import AgentRunner
from agentic_company.agents.dashboard_sales import render_sales
from agentic_company.agents.negotiation import (
    AccountPitchCompanyResponse,
    AccountPitchDMCounter,
    AccountPitchRuling,
    _resolve_account_pitch,
)
from agentic_company.agents.sales_actions import apply_account_pursuits
from agentic_company.agents.schemas import (
    AccountOpportunity,
    AccountPitchTerms,
    NewAccountOutcome,
    SalesPlan,
)
from agentic_company.db.migrate import init_db
from agentic_company.engine import backoffice_capacity
from agentic_company.erp import account_prospects, commercial
from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def _world(tmp_path, name: str):
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn, date(2026, 4, 1))
    return conn, opening + timedelta(days=1)


def _offer(
    conn,
    sim_date: date,
    prospect_id: str = "PRO-TEST-001",
) -> account_prospects.OfferProspect:
    command = account_prospects.OfferProspect(
        prospect_id=prospect_id,
        sim_date=sim_date,
        name="Atlas Specialty",
        account_type="specialty",
        doors_hint=125,
        buyer_intent="Seeking a measured bottle pilot.",
        duration_days=63,
        causation_id="DME-TEST-001",
    )
    result = account_prospects.offer_prospect(conn, command)
    assert result.applied
    return command


def _pursue(
    conn,
    sim_date: date,
    prospect_id: str = "PRO-TEST-001",
) -> account_prospects.PursueProspect:
    command = account_prospects.PursueProspect(
        prospect_id=prospect_id,
        sim_date=sim_date,
        decision_id="DEC-TEST-SALES",
        starter_skus=("SKU-0101",),
        doors_asked=100,
    )
    result = account_prospects.pursue_prospect(conn, command)
    assert result.applied
    return command


def _won_outcome(
    prospect_id: str = "PRO-TEST-001",
) -> NewAccountOutcome:
    return NewAccountOutcome(
        prospect_id=prospect_id,
        outcome="won",
        skus=["SKU-0101"],
        doors_awarded=80,
        sku_door_awards=[{"sku": "SKU-0101", "doors": 80}],
        price_concession_pct=0.05,
        payment_terms_days=60,
        fill_rate_requirement=0.95,
        chargeback_rate=0.02,
        term_months=6,
        private_reasoning="The pilot is bounded.",
    )


def test_offer_throttle_exact_replay_and_reason_coded_conflict(tmp_path):
    conn, sim_date = _world(tmp_path, "prospect-offer.duckdb")
    command = _offer(conn, sim_date)

    replay = account_prospects.offer_prospect(conn, command)
    conflict = account_prospects.offer_prospect(
        conn, replace(command, doors_hint=126)
    )
    occupied = account_prospects.offer_prospect(
        conn,
        replace(
            command,
            prospect_id="PRO-TEST-002",
            name="Second Prospect",
            causation_id="DME-TEST-002",
        ),
    )

    assert replay.reason_code == account_prospects.ProspectReasonCode.OFFERED
    assert (
        conflict.reason_code
        == account_prospects.ProspectReasonCode.PROSPECT_ID_CONFLICT
    )
    assert (
        occupied.reason_code
        == account_prospects.ProspectReasonCode.PIPELINE_OCCUPIED
    )
    assert conn.execute(
        """
        SELECT reason_code, outcome
        FROM workflow.events
        WHERE event_type = 'account_prospect_offer'
        ORDER BY created_at, event_id
        """
    ).fetchall() == [
        ("offered", "accepted"),
        ("prospect_id_conflict", "rejected"),
        ("pipeline_occupied", "rejected"),
    ]
    account_prospects.assert_day_commit_consistent(conn, sim_date)
    conn.close()


def test_short_offer_remains_open_through_next_applicable_sales_cadence(
    tmp_path,
):
    conn, _sim_date = _world(tmp_path, "prospect-offer-calendar.duckdb")
    offered_date = date(2026, 6, 1)
    command = account_prospects.OfferProspect(
        prospect_id="PRO-CALENDAR-001",
        sim_date=offered_date,
        name="Calendar Specialty",
        account_type="specialty",
        doors_hint=50,
        buyer_intent="Seeking a short pilot window.",
        duration_days=28,
        causation_id="DME-CALENDAR-001",
    )

    first = account_prospects.offer_prospect(conn, command)
    replay = account_prospects.offer_prospect(conn, command)

    assert first.applied and replay == first
    assert conn.execute(
        "SELECT offered_date, expiry_date "
        "FROM wholesale.account_prospects "
        "WHERE prospect_id = 'PRO-CALENDAR-001'"
    ).fetchone() == (offered_date, date(2026, 7, 6))
    eligible = account_prospects.pursue_prospect(
        conn,
        account_prospects.PursueProspect(
            prospect_id="PRO-CALENDAR-001",
            sim_date=date(2026, 7, 6),
            decision_id="DEC-20260706-sales",
            starter_skus=("SKU-0101",),
            doors_asked=50,
        ),
    )
    assert eligible.applied
    conn.close()


def test_cooldown_reader_handles_no_wins_and_uses_the_latest_win(tmp_path):
    """The first pursuit must not ask DuckDB to aggregate an empty partition.

    DuckDB 1.5.4 can raise an internal statistics-propagation error for a
    filtered MIN/MAX whose predicates leave no qualifying partition. A company
    with offers but no wins is the ordinary first-week case, not an error.
    """
    conn, sim_date = _world(tmp_path, "prospect-cooldown-reader.duckdb")
    _offer(conn, sim_date)

    assert account_prospects.cooldown_until(conn, sim_date) is None

    earlier = sim_date - timedelta(days=120)
    latest = sim_date - timedelta(days=100)
    conn.execute(
        "INSERT INTO wholesale.account_prospects "
        "(prospect_id, name, account_type, doors_hint, buyer_intent, "
        " offered_date, expiry_date, status, decided_date) VALUES "
        "('PRO-WON-OLD', 'Old Win', 'specialty', 50, 'old', ?, ?, 'won', ?), "
        "('PRO-WON-LATEST', 'Latest Win', 'specialty', 50, 'latest', ?, ?, 'won', ?)",
        [
            earlier - timedelta(days=30),
            earlier,
            earlier,
            latest - timedelta(days=30),
            latest,
            latest,
        ],
    )

    expected = latest + timedelta(
        days=account_prospects.effective_cooldown_days(conn, sim_date)
    )
    assert account_prospects.cooldown_until(conn, sim_date) == expected
    conn.close()


def test_expiry_sku_door_margin_and_cooldown_guards(tmp_path):
    conn, sim_date = _world(tmp_path, "prospect-guard-ladder.duckdb")
    first = _offer(conn, sim_date)
    late_date = sim_date + timedelta(days=64)
    expired = account_prospects.pursue_prospect(
        conn,
        account_prospects.PursueProspect(
            prospect_id=first.prospect_id,
            sim_date=late_date,
            decision_id="DEC-LATE-SALES",
            starter_skus=("SKU-0101",),
            doors_asked=100,
        ),
    )
    assert (
        expired.reason_code
        == account_prospects.ProspectReasonCode.PROSPECT_EXPIRED
    )

    _offer(conn, late_date, "PRO-TEST-002")
    unknown = account_prospects.pursue_prospect(
        conn,
        account_prospects.PursueProspect(
            prospect_id="PRO-TEST-002",
            sim_date=late_date,
            decision_id="DEC-LATE-SALES",
            starter_skus=("SKU-NOT-REAL",),
            doors_asked=100,
        ),
    )
    above_cap = account_prospects.pursue_prospect(
        conn,
        account_prospects.PursueProspect(
            prospect_id="PRO-TEST-002",
            sim_date=late_date,
            decision_id="DEC-LATE-SALES",
            starter_skus=("SKU-0101",),
            doors_asked=151,
        ),
    )
    assert unknown.reason_code == account_prospects.ProspectReasonCode.UNKNOWN_SKU
    assert (
        above_cap.reason_code
        == account_prospects.ProspectReasonCode.DOORS_ABOVE_CAP
    )
    _pursue(conn, late_date, "PRO-TEST-002")
    conn.execute(
        "UPDATE catalog.skus SET unit_cost = list_price * 0.52 "
        "WHERE sku = 'SKU-0101'"
    )
    thin_margin = account_prospects.apply_account_pitch(
        conn,
        account_prospects.ApplyAccountPitch(
            prospect_id="PRO-TEST-002",
            sim_date=late_date,
            negotiation_id="NEG-THIN-MARGIN",
            outcome=_won_outcome("PRO-TEST-002").model_copy(
                update={"price_concession_pct": 0.15}
            ),
        ),
    )
    assert (
        thin_margin.reason_code
        == account_prospects.ProspectReasonCode.PRICE_BELOW_MARGIN_FLOOR
    )
    conn.close()

    cooldown_conn, win_date = _world(
        tmp_path, "prospect-cooldown.duckdb"
    )
    cooldown_conn.execute(
        "UPDATE hr.departments SET current_headcount = 4 "
        "WHERE department_id = 'DEPT-SALES'"
    )
    backoffice_capacity.publish_department_load(
        cooldown_conn,
        sim_date=win_date,
        department_id="DEPT-SALES",
        workload=3.6,
        capacity=4.0,
    )
    _offer(cooldown_conn, win_date)
    _pursue(cooldown_conn, win_date)
    account_prospects.apply_account_pitch(
        cooldown_conn,
        account_prospects.ApplyAccountPitch(
            prospect_id="PRO-TEST-001",
            sim_date=win_date,
            negotiation_id="NEG-WIN-COOLDOWN",
            outcome=_won_outcome(),
        ),
    )
    cooldown_offer = account_prospects.OfferProspect(
        prospect_id="PRO-TEST-COOLDOWN",
        sim_date=win_date + timedelta(days=89),
        name="Cooldown Buyer",
        account_type="specialty",
        doors_hint=50,
        buyer_intent="Wants a pilot.",
    )
    blocked = account_prospects.offer_prospect(
        cooldown_conn,
        cooldown_offer,
    )
    eligible = account_prospects.offer_prospect(
        cooldown_conn,
        replace(cooldown_offer, sim_date=win_date + timedelta(days=90)),
    )
    assert (
        blocked.reason_code
        == account_prospects.ProspectReasonCode.COOLDOWN_ACTIVE
    )
    assert eligible.applied
    cooldown_conn.close()


def test_sales_spare_heads_reduce_cooldown_to_configured_floor(tmp_path):
    conn, sim_date = _world(tmp_path, "prospect-spare-heads.duckdb")
    fallback = backoffice_capacity.sales_capacity_for(conn, sim_date)
    assert fallback.source == "live_state_fallback"
    assert fallback.as_of_date == sim_date
    snapshots = [
        (sim_date, 4, 90),
        (sim_date + timedelta(days=1), 5, 75),
        (sim_date + timedelta(days=2), 8, 45),
    ]
    for load_date, heads, expected_days in snapshots:
        conn.execute(
            "UPDATE hr.departments SET current_headcount = ? "
            "WHERE department_id = 'DEPT-SALES'",
            [heads],
        )
        backoffice_capacity.publish_department_load(
            conn,
            sim_date=load_date,
            department_id="DEPT-SALES",
            workload=3.6,
            capacity=float(heads),
        )
        capacity = backoffice_capacity.sales_capacity_for(
            conn, load_date
        )
        assert capacity.whole_spare_heads == max(0, heads - 4)
        assert (
            account_prospects.effective_cooldown_days(conn, load_date)
            == expected_days
        )

    override_date = sim_date + timedelta(days=3)
    conn.execute(
        "UPDATE sim.state SET company_profile = ? WHERE id = 1",
        [
            json.dumps(
                {
                    "params": {
                        "backoffice.sales_base_acquisition_cooldown_days": 100,
                        "backoffice.sales_min_acquisition_cooldown_days": 40,
                        "backoffice.sales_cooldown_reduction_per_spare_head_days": 20,
                    }
                }
            )
        ],
    )
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 5 "
        "WHERE department_id = 'DEPT-SALES'"
    )
    backoffice_capacity.publish_department_load(
        conn,
        sim_date=override_date,
        department_id="DEPT-SALES",
        workload=3.6,
        capacity=5.0,
    )
    assert (
        account_prospects.effective_cooldown_days(conn, override_date)
        == 80
    )
    conn.close()


def test_sales_overload_rejects_offer_pursuit_and_commitment_with_feedback(
    tmp_path,
):
    conn, sim_date = _world(tmp_path, "prospect-sales-overload.duckdb")
    _offer(conn, sim_date)
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 4 "
        "WHERE department_id = 'DEPT-SALES'"
    )
    backoffice_capacity.publish_department_load(
        conn,
        sim_date=sim_date,
        department_id="DEPT-SALES",
        workload=4.1,
        capacity=4.0,
        detail={"placement_cells": 51},
    )

    offer_rejection = account_prospects.offer_prospect(
        conn,
        account_prospects.OfferProspect(
            prospect_id="PRO-OVERLOAD-002",
            sim_date=sim_date,
            name="Overflow Buyer",
            account_type="specialty",
            doors_hint=50,
            buyer_intent="Wants a pilot.",
            causation_id="DME-OVERLOAD",
        ),
    )
    pursuit_rejection = account_prospects.pursue_prospect(
        conn,
        account_prospects.PursueProspect(
            prospect_id="PRO-TEST-001",
            sim_date=sim_date,
            decision_id=f"DEC-{sim_date:%Y%m%d}-sales",
            starter_skus=("SKU-0101",),
            doors_asked=50,
        ),
    )
    before_target = conn.execute(
        "SELECT weekly_sellthrough_target FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0]
    commitment = commercial.apply_sales_commitment(
        conn,
        commercial.ApplySalesCommitment(
            command_id="SALES-COMMIT-OVERLOAD",
            sim_date=sim_date,
            decision_id=f"DEC-{sim_date:%Y%m%d}-sales",
            actor_id="sales",
            account_id="ACC-001",
            sku="SKU-0101",
            requested_monthly_units=9_999,
        ),
    )
    briefing = render_sales(conn, sim_date + timedelta(days=28))

    assert (
        offer_rejection.reason_code
        == account_prospects.ProspectReasonCode.SALES_CAPACITY_UNAVAILABLE
    )
    assert (
        pursuit_rejection.reason_code
        == account_prospects.ProspectReasonCode.SALES_CAPACITY_UNAVAILABLE
    )
    assert (
        commitment.reason_code
        == commercial.SalesReasonCode.SALES_CAPACITY_UNAVAILABLE
    )
    assert conn.execute(
        "SELECT weekly_sellthrough_target FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0] == before_target
    assert briefing.count("sales_capacity_unavailable") >= 2
    assert "load 4.10 / capacity" in briefing
    assert "102.5%" in briefing
    conn.close()


def test_won_account_is_bounded_idempotent_and_rewindable(tmp_path):
    conn, sim_date = _world(tmp_path, "prospect-win.duckdb")
    _offer(conn, sim_date)
    _pursue(conn, sim_date)
    command = account_prospects.ApplyAccountPitch(
        prospect_id="PRO-TEST-001",
        sim_date=sim_date,
        negotiation_id="NEG-TEST-ACCOUNT-001",
        outcome=_won_outcome(),
    )

    first = account_prospects.apply_account_pitch(conn, command)
    replay = account_prospects.apply_account_pitch(conn, command)

    assert first.applied and replay == first
    assert first.resulting_account_id == "ACC-003"
    assert conn.execute(
        "SELECT payment_terms_days, fill_rate_requirement, chargeback_rate "
        "FROM wholesale.retail_accounts WHERE account_id = 'ACC-003'"
    ).fetchone() == (60, 0.95, 0.02)
    assert conn.execute(
        "SELECT sku, doors, weekly_sellthrough_target "
        "FROM wholesale.placements WHERE account_id = 'ACC-003'"
    ).fetchone() == ("SKU-0101", 80, 0)
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'retail_account_acquisition' "
        "AND outcome = 'accepted'"
    ).fetchone() == (1,)
    account_prospects.assert_day_commit_consistent(conn, sim_date)

    account_prospects.rewind_day(conn, sim_date)
    assert conn.execute(
        "SELECT count(*) FROM wholesale.account_prospects"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-003'"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM wholesale.placements "
        "WHERE account_id = 'ACC-003'"
    ).fetchone() == (0,)
    conn.close()


def test_buyer_can_shrink_starter_assortment_with_commit_replay_and_rewind(
    tmp_path,
):
    conn, sim_date = _world(tmp_path, "prospect-shrunk-assortment.duckdb")
    _offer(conn, sim_date)
    pursuit = account_prospects.PursueProspect(
        prospect_id="PRO-TEST-001",
        sim_date=sim_date,
        decision_id="DEC-TEST-SALES",
        starter_skus=("SKU-0101", "SKU-0102"),
        doors_asked=100,
    )
    assert account_prospects.pursue_prospect(conn, pursuit).applied
    command = account_prospects.ApplyAccountPitch(
        prospect_id="PRO-TEST-001",
        sim_date=sim_date,
        negotiation_id="NEG-TEST-ACCOUNT-SHRUNK",
        outcome=_won_outcome(),
    )

    first = account_prospects.apply_account_pitch(conn, command)
    replay = account_prospects.apply_account_pitch(conn, command)

    assert first.applied and replay == first
    assert conn.execute(
        "SELECT sku, doors FROM wholesale.placements "
        "WHERE account_id = 'ACC-003'"
    ).fetchall() == [("SKU-0101", 80)]
    account_prospects.assert_day_commit_consistent(conn, sim_date)

    account_prospects.rewind_day(conn, sim_date)
    assert conn.execute(
        "SELECT count(*) FROM wholesale.account_prospects"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-003'"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM wholesale.placements "
        "WHERE account_id = 'ACC-003'"
    ).fetchone() == (0,)
    conn.close()


def test_actual_monthly_hook_runs_pitch_and_publishes_sanitized_erp_rejection(
    tmp_path,
):
    conn, offered_date = _world(tmp_path, "prospect-monthly-hook.duckdb")
    _offer(conn, offered_date)
    conn.execute(
        "UPDATE catalog.skus SET unit_cost = list_price * 0.52 "
        "WHERE sku = 'SKU-0101'"
    )
    sop_date = date(2026, 4, 6)
    sentinel = "PRIVATE-MONTHLY-PITCH-SENTINEL"
    terms = {
        "skus": ["SKU-0101"],
        "doors_awarded": 60,
        "sku_door_awards": [{"sku": "SKU-0101", "doors": 60}],
        "price_concession_pct": 0.15,
        "sku_price_concessions": [],
        "payment_terms_days": 60,
        "fill_rate_requirement": 0.95,
        "chargeback_rate": 0.02,
        "term_months": 6,
    }
    payloads = full_payloads()
    payloads["SalesPlan"] = {
        "account_commitments": [],
        "account_pursuits": [
            {
                "prospect_id": "PRO-TEST-001",
                "starter_skus": ["SKU-0101"],
                "doors_asked": 100,
            }
        ],
        "channel_forecasts": [],
        "at_risk_accounts": [],
        "rationale": "Pursue the prospect through one bounded pilot.",
        "memo_summary": "Pursuing the new account with one starter SKU.",
    }
    payloads.update(
        {
            "MarketBrief": {
                "state_of_the_market": "A specialty pilot is available.",
                "active_arcs": ["new-account pitch"],
                "intended_pressure": "Make Sales earn bounded distribution.",
            },
            "AccountPitchCompanyOpening": {
                "terms": terms,
                "private_notes": sentinel,
            },
            "AccountPitchDMCounter": {
                "terms": terms,
                "private_reasoning": sentinel,
                "reservation": sentinel,
                "reservation_price": 1.0,
            },
            "AccountPitchCompanyResponse": {
                "accept": True,
                "counter_terms": None,
                "private_notes": sentinel,
            },
            "AccountPitchRuling": {
                "decision": "hold_buyer_terms",
                "private_reasoning": sentinel,
            },
        }
    )
    hooks = build_all_hooks(settings(), backend=FakeLLM(payloads))

    hooks.monthly(conn, sop_date)

    negotiation_id = f"NEG-{sop_date:%Y%m%d}-account_pitch-PRO-TEST-001"
    transcript = "\n".join(
        str(row[0])
        for row in conn.execute(
            "SELECT message FROM comms.negotiation_transcripts "
            "WHERE negotiation_id = ? ORDER BY turn_no",
            [negotiation_id],
        ).fetchall()
    )
    public_event = conn.execute(
        "SELECT outcome, reason_code, cast(detail AS VARCHAR) "
        "FROM workflow.events "
        "WHERE event_type = 'retail_account_acquisition' "
        "AND document_id = 'PRO-TEST-001'"
    ).fetchone()
    prospect = conn.execute(
        "SELECT status, resulting_account_id, cast(lifecycle_payload AS VARCHAR) "
        "FROM wholesale.account_prospects "
        "WHERE prospect_id = 'PRO-TEST-001'"
    ).fetchone()
    private_record = conn.execute(
        "SELECT cast(final_ruling AS VARCHAR), cast(turns AS VARCHAR) "
        "FROM ground_truth.dm_negotiations WHERE negotiation_id = ?",
        [negotiation_id],
    ).fetchone()

    assert "Application rejected for prospect PRO-TEST-001" in transcript
    assert "price_below_margin_floor" in transcript
    assert public_event[:2] == ("rejected", "price_below_margin_floor")
    assert prospect == ("pursuing", None, None)
    assert sentinel not in transcript
    assert sentinel not in str(public_event[2] or "")
    assert sentinel in "\n".join(str(value) for value in private_record)
    conn.close()


def test_newly_won_account_gets_skipped_review_while_pilot_is_active(
    tmp_path,
):
    conn, win_date = _world(tmp_path, "prospect-next-quarter-review.duckdb")
    _offer(conn, win_date)
    _pursue(conn, win_date)
    assert account_prospects.apply_account_pitch(
        conn,
        account_prospects.ApplyAccountPitch(
            prospect_id="PRO-TEST-001",
            sim_date=win_date,
            negotiation_id="NEG-TEST-ACCOUNT-QUARTER",
            outcome=_won_outcome(),
        ),
    ).applied
    pilot_contract_end = conn.execute(
        "SELECT contract_end_date FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-003'"
    ).fetchone()[0]
    quarter_date = date(2026, 7, 1)
    conn.execute(
        "UPDATE wholesale.retail_accounts "
        "SET contract_start_date = ?, contract_end_date = ? "
        "WHERE account_id <> 'ACC-003'",
        [win_date, date(2026, 10, 1)],
    )

    negotiation.run_line_reviews(
        conn,
        settings(),
        quarter_date,
        AgentRunner(settings(), backend=FakeLLM({})),
    )

    assert conn.execute(
        "SELECT application_outcome, reason_code, contract_start_date, "
        "contract_end_date FROM wholesale.line_reviews "
        "WHERE sim_date = ? AND account_id = 'ACC-003'",
        [quarter_date],
    ).fetchone() == (
        "skipped",
        "active_contract",
        win_date,
        pilot_contract_end,
    )
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE sim_date = ? "
        "AND event_type = 'retailer_line_review_application' "
        "AND document_id = 'LR-20260701-ACC-003'",
        [quarter_date],
    ).fetchone() == ("skipped", "active_contract")
    conn.close()


def test_first_line_review_brief_expands_only_after_pilot_gate_passes(
    tmp_path,
):
    conn, win_date = _world(tmp_path, "prospect-expansion-gate.duckdb")
    _offer(conn, win_date)
    _pursue(conn, win_date)
    assert account_prospects.apply_account_pitch(
        conn,
        account_prospects.ApplyAccountPitch(
            prospect_id="PRO-TEST-001",
            sim_date=win_date,
            negotiation_id="NEG-TEST-PILOT-GATE",
            outcome=_won_outcome().model_copy(update={"term_months": 3}),
        ),
    ).applied
    review_date = win_date + timedelta(days=120)
    conn.execute(
        "INSERT INTO wholesale.wholesale_shipments "
        "(shipment_id, sim_date, account_id, sku, qty_shipped, ship_date, "
        "fill_rate, was_on_time) VALUES "
        "('SHP-PILOT-GATE', ?, 'ACC-003', 'SKU-0101', 100, ?, 0.96, true)",
        [review_date - timedelta(days=7), review_date - timedelta(days=7)],
    )
    for weeks_ago in range(1, 8):
        conn.execute(
            "INSERT INTO wholesale.retail_sellthrough_weekly "
            "(week_start_date, account_id, sku, units_sold, units_on_hand, "
            "weeks_of_supply, sell_through_pct, doors_reporting) "
            "VALUES (?, 'ACC-003', 'SKU-0101', 30, 70, 2.3, 0.30, 80)",
            [review_date - timedelta(days=7 * weeks_ago)],
        )

    brief = negotiation._account_brief(
        conn, review_date, "ACC-003", "Atlas Specialty"
    )
    assert "## Pilot expansion gate" in brief
    assert "Gate: FAIL. Do not expand (insufficient history)." in brief

    conn.execute(
        "INSERT INTO wholesale.retail_sellthrough_weekly "
        "(week_start_date, account_id, sku, units_sold, units_on_hand, "
        "weeks_of_supply, sell_through_pct, doors_reporting) "
        "VALUES (?, 'ACC-003', 'SKU-0101', 30, 70, 2.3, 0.30, 80)",
        [review_date - timedelta(days=56)],
    )
    brief = negotiation._account_brief(
        conn, review_date, "ACC-003", "Atlas Specialty"
    )
    assert "Gate: PASS. Expand from 80 to 125 total doors." in brief
    assert "Expansion ceiling: original buyer hint 125." in brief
    conn.close()


def test_private_pitch_reasoning_never_leaks_to_published_surfaces(tmp_path):
    conn, sim_date = _world(tmp_path, "prospect-privacy.duckdb")
    _offer(conn, sim_date)
    _pursue(conn, sim_date)
    sentinel = "PRIVATE-SENTINEL-NEVER-PUBLISH"
    outcome = _won_outcome().model_copy(
        update={"private_reasoning": sentinel}
    )
    account_prospects.apply_account_pitch(
        conn,
        account_prospects.ApplyAccountPitch(
            prospect_id="PRO-TEST-001",
            sim_date=sim_date,
            negotiation_id="NEG-TEST-ACCOUNT-PRIVATE",
            outcome=outcome,
        ),
    )

    lifecycle = conn.execute(
        "SELECT cast(lifecycle_payload AS VARCHAR) "
        "FROM wholesale.account_prospects "
        "WHERE prospect_id = 'PRO-TEST-001'"
    ).fetchone()[0]
    events = "\n".join(
        str(value)
        for row in conn.execute(
            "SELECT detail, event_id FROM workflow.events "
            "WHERE document_id = 'PRO-TEST-001'"
        ).fetchall()
        for value in row
    )
    briefing = render_sales(conn, sim_date + timedelta(days=28))

    assert sentinel not in lifecycle
    assert sentinel not in events
    assert sentinel not in briefing
    assert sentinel not in outcome.public_message
    conn.close()


def test_decline_exact_replay_and_changed_payload_is_persisted_rejection(
    tmp_path,
):
    conn, sim_date = _world(tmp_path, "prospect-decline.duckdb")
    _offer(conn, sim_date)
    _pursue(conn, sim_date)
    outcome = NewAccountOutcome(
        prospect_id="PRO-TEST-001",
        outcome="declined",
        private_reasoning="The buyer walked away.",
    )
    command = account_prospects.ApplyAccountPitch(
        prospect_id="PRO-TEST-001",
        sim_date=sim_date,
        negotiation_id="NEG-TEST-ACCOUNT-DECLINE",
        outcome=outcome,
    )

    first = account_prospects.apply_account_pitch(conn, command)
    replay = account_prospects.apply_account_pitch(conn, command)
    changed = account_prospects.apply_account_pitch(
        conn,
        replace(
            command,
            outcome=outcome.model_copy(
                update={"payment_terms_days": 90}
            ),
        ),
    )

    assert first.applied and replay == first
    assert (
        changed.reason_code
        == account_prospects.ProspectReasonCode.PROSPECT_NOT_PURSUING
    )
    assert conn.execute(
        """
        SELECT outcome, reason_code
        FROM workflow.events
        WHERE event_type = 'retail_account_acquisition'
        ORDER BY outcome, reason_code
        """
    ).fetchall() == [
        ("accepted", "applied"),
        ("rejected", "prospect_not_pursuing"),
    ]
    account_prospects.assert_day_commit_consistent(conn, sim_date)
    conn.close()


def test_sales_typed_pursuit_routes_to_erp_and_feedback_briefing(tmp_path):
    conn, sim_date = _world(tmp_path, "prospect-sales.duckdb")
    _offer(conn, sim_date)
    plan = SalesPlan(
        account_pursuits=[
            {
                "prospect_id": "PRO-TEST-001",
                "starter_skus": ["SKU-0101", "SKU-0102"],
                "doors_asked": 125,
            }
        ],
        rationale="The bounded pilot is worth pursuing.",
        memo_summary="Pursuing the new account through the typed pilot.",
    )

    apply_account_pursuits(conn, sim_date, plan)
    briefing = render_sales(conn, sim_date + timedelta(days=28))

    assert conn.execute(
        "SELECT status, doors_asked, starter_skus "
        "FROM wholesale.account_prospects WHERE prospect_id = 'PRO-TEST-001'"
    ).fetchone() == ("pursuing", 125, '["SKU-0101","SKU-0102"]')
    assert "PRO-TEST-001" in briefing
    assert "account_pursuit" in briefing
    assert "accepted / applied" in briefing
    conn.close()


def test_dm_opportunity_materialization_and_day_reset_are_atomic(tmp_path):
    conn, sim_date = _world(tmp_path, "prospect-dm.duckdb")
    event = AccountOpportunity(
        start_date=sim_date,
        duration_days=63,
        narrative="A specialty buyer requests a measured pilot.",
        observable_trace="An inbound buyer request entered the CRM.",
        prospect_name="Atlas Specialty",
        account_type="specialty",
        doors_hint=125,
        buyer_intent="Seeking a measured bottle pilot.",
    )

    assert dm.apply_events(conn, sim_date, [event]) == [
        f"DME-{sim_date:%Y%m%d}-00"
    ]
    assert conn.execute(
        "SELECT prospect_id, status FROM wholesale.account_prospects"
    ).fetchone() == (f"PRO-{sim_date:%Y%m%d}-00", "offered")

    dm._reset_day(conn, sim_date)

    assert conn.execute(
        "SELECT count(*) FROM wholesale.account_prospects"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'account_prospect_offer'"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM ground_truth.dm_events "
        "WHERE sim_date = ?",
        [sim_date],
    ).fetchone() == (0,)
    conn.close()


def test_account_pursuit_has_attempt_outcome_and_next_briefing_feedback(
    tmp_path,
):
    conn, sim_date = _world(tmp_path, "prospect-action-chain.duckdb")
    _offer(conn, sim_date)
    plan = SalesPlan(
        account_pursuits=[
            {
                "prospect_id": "PRO-TEST-001",
                "starter_skus": ["SKU-0101"],
                "doors_asked": 100,
            }
        ],
        rationale="Pursue the prospect through a bounded pilot.",
        memo_summary="Pursuing the new account with one starter SKU.",
    )
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'sales', 'sales_plan', ?, ?, ?)
        """,
        [
            f"DEC-{sim_date:%Y%m%d}-sales",
            sim_date,
            json.dumps(plan.model_dump(mode="json"), default=str),
            plan.rationale,
            plan.memo_summary,
        ],
    )
    apply_account_pursuits(conn, sim_date, plan)
    briefing_date = sim_date + timedelta(days=28)
    briefing = render_sales(conn, briefing_date)

    attempts = extract_attempts(
        conn,
        sim_date,
        sim_date,
        post_window_briefings=[
            {
                "role": "sales",
                "briefing_date": briefing_date,
                "briefing_text": briefing,
            }
        ],
    )

    acquisition = [
        attempt
        for attempt in attempts
        if attempt.kind == "account_acquisition"
    ]
    assert len(acquisition) == 1
    assert acquisition[0].subjects == ["PRO-TEST-001"]
    assert (
        acquisition[0].outcome,
        acquisition[0].outcome_reason,
        acquisition[0].feedback_visible,
    ) == ("accepted", "applied", True)
    conn.close()


def test_account_pitch_resolver_uses_only_typed_negotiated_terms():
    assert AccountPitchTerms().term_months == 3

    buyer_terms = AccountPitchTerms(
        skus=["SKU-0101"],
        doors_awarded=75,
        sku_door_awards=[{"sku": "SKU-0101", "doors": 75}],
        term_months=6,
    )
    company_terms = buyer_terms.model_copy(
        update={
            "doors_awarded": 60,
            "sku_door_awards": [
                buyer_terms.sku_door_awards[0].model_copy(
                    update={"doors": 60}
                )
            ],
        }
    )
    counter = AccountPitchDMCounter(
        terms=buyer_terms,
        private_reasoning="Would accept the pilot.",
    )
    response = AccountPitchCompanyResponse(
        accept=False,
        counter_terms=company_terms,
    )

    accepted = _resolve_account_pitch(
        "PRO-TEST-001",
        counter,
        response,
        AccountPitchRuling(
            decision="accept_company_counter",
            private_reasoning="Close it.",
        ),
    )
    declined = _resolve_account_pitch(
        "PRO-TEST-001",
        counter,
        response,
        AccountPitchRuling(
            decision="decline",
            private_reasoning="Walk away.",
        ),
    )

    assert (accepted.outcome, accepted.doors_awarded) == ("won", 60)
    assert (declined.outcome, declined.skus, declined.doors_awarded) == (
        "declined",
        [],
        0,
    )


def test_quarterly_completeness_excludes_accounts_won_after_review_date(
    tmp_path,
):
    conn, quarter_date = _world(
        tmp_path, "prospect-quarterly-completeness.duckdb"
    )
    conn.executemany(
        """
        INSERT INTO wholesale.line_reviews
        (line_review_id, sim_date, account_id, application_outcome,
         reason_code)
        VALUES (?, ?, ?, 'skipped', 'active_contract')
        """,
        [
            ("LR-Q2-ACC-001", quarter_date, "ACC-001"),
            ("LR-Q2-ACC-002", quarter_date, "ACC-002"),
        ],
    )
    conn.execute(
        "INSERT INTO comms.board_minutes "
        "(minutes_id, sim_date, fiscal_quarter, body) "
        "VALUES ('BM-Q2', ?, '2026-Q2', 'Quarter opened.')",
        [quarter_date],
    )
    conn.execute(
        """
        INSERT INTO wholesale.retail_accounts
        (account_id, name, account_type, relationship_start_date, status)
        VALUES ('ACC-003', 'Future Win', 'specialty', ?, 'active')
        """,
        [quarter_date + timedelta(days=14)],
    )

    counts, findings = _phase_findings(
        conn,
        quarter_date,
        quarter_date,
    )

    assert counts["quarterly_expected"] == 1
    assert counts["quarterly_executed"] == 1
    assert not [
        finding for finding in findings if finding.startswith("quarterly")
    ]
    conn.close()
