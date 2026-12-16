"""Focused coverage for Marketing envelope semantics and shadow economics."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from agentic_company import department_kpis
from agentic_company.agents import marketing_review, preflight, weekly_actions
from agentic_company.agents.department_recording import record_decision
from agentic_company.agents.dashboard_ceo import render_ceo
from agentic_company.agents.dashboard_marketing import render_marketing
from agentic_company.agents.marketing_budget import marketing_budget_position
from agentic_company.agents.schemas import MarketingPlan, PaidSpendDisposition
from agentic_company.db.migrate import init_db
from agentic_company.engine.marketing_planning import (
    project_weekly_spend_scale,
    trailing_acquisition_performance,
)
from agentic_company.engine.events import record_event
from agentic_company.engine.simtime import fiscal_quarter
from agentic_company.simulation import run_tick

from test_agents import START_DATE, build_world, settings


def _record_ceo_envelope(conn, sim_date, amount: float) -> None:
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'ceo', 'ceo_decision', ?, '', '')",
        [
            f"DEC-{sim_date:%Y%m%d}-ceo-budget-test",
            sim_date,
            json.dumps({"budget_envelopes": {"marketing": amount}}),
        ],
    )


def _set_marketing_plan(conn, sim_date, weekly_spend: float) -> None:
    per_channel = weekly_spend / 3.0
    payload = json.dumps(
        {
            "spend_by_channel": {
                "paid_search": per_channel,
                "paid_social": per_channel,
                "affiliate": per_channel,
            }
        }
    )
    decision_id = f"DEC-{sim_date:%Y%m%d}-marketing-planning-test"
    conn.execute(
        "DELETE FROM ground_truth.decisions WHERE decision_id = ?",
        [decision_id],
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'marketing', 'marketing_plan', ?, '', '')",
        [decision_id, sim_date, payload],
    )


def _high_opportunity_world(tmp_path, name: str):
    conn = build_world(tmp_path, name)
    _set_marketing_plan(conn, START_DATE, 2_100.0)
    run_tick(conn, 7, echo_sanity=False)
    review_day = START_DATE + timedelta(days=7)
    _record_ceo_envelope(conn, review_day, 1_000_000.0)
    return conn, review_day


def _paid_plan(
    weekly_per_channel: float,
    disposition: PaidSpendDisposition | None = None,
) -> MarketingPlan:
    return MarketingPlan(
        spend_by_channel={
            "paid_search": weekly_per_channel,
            "paid_social": weekly_per_channel,
            "affiliate": weekly_per_channel,
        },
        paid_spend_disposition=disposition,
        promos=[],
        rationale="Paid acquisition plan follows the modeled evidence.",
        memo_summary="Paid acquisition was explicitly dispositioned.",
    )


def test_budget_position_converts_monthly_guidance_without_consuming_it(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "marketing-budget-position.duckdb")
    _record_ceo_envelope(conn, START_DATE, 40_000.0)

    position = marketing_budget_position(
        conn,
        START_DATE,
        current_weekly_plan=8_000.0,
        team_monthly_capacity=100_000.0,
    )

    assert position.monthly_envelope == 40_000.0
    assert position.weekly_ceiling == pytest.approx(40_000.0 * 7.0 / 30.0)
    assert position.current_weekly_plan == 8_000.0
    assert position.weekly_headroom == pytest.approx(1_333.333333)
    assert position.team_monthly_capacity == 100_000.0
    conn.close()


def test_shadow_projection_is_deterministic_read_only_and_incremental(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "marketing-shadow.duckdb")
    run_tick(conn, 7, echo_sanity=False)
    planning_day = START_DATE + timedelta(days=7)
    before = conn.execute(
        "SELECT (SELECT count(*) FROM ground_truth.params_daily), "
        "       (SELECT count(*) FROM marketing.ad_spend_daily), "
        "       (SELECT count(*) FROM ground_truth.decisions)"
    ).fetchone()

    first = project_weekly_spend_scale(
        conn,
        planning_day,
        weekly_ceiling=1_000_000.0,
        monthly_capacity=1_000_000.0,
    )
    second = project_weekly_spend_scale(
        conn,
        planning_day,
        weekly_ceiling=1_000_000.0,
        monthly_capacity=1_000_000.0,
    )
    no_change = project_weekly_spend_scale(
        conn,
        planning_day,
        weekly_ceiling=1_000_000.0,
        monthly_capacity=1_000_000.0,
        scale_factor=1.0,
    )

    assert first is not None
    assert first == second
    assert first.candidate_weekly_spend == pytest.approx(
        first.current_weekly_spend * 1.2
    )
    assert first.modeled_incremental_sessions > 0
    assert first.modeled_incremental_orders > 0
    assert first.modeled_incremental_revenue > 0
    assert first.modeled_marginal_roas is not None
    assert first.modeled_marginal_roas > 0
    assert no_change is not None
    assert no_change.candidate_weekly_spend == no_change.current_weekly_spend
    assert no_change.modeled_incremental_sessions == pytest.approx(0.0)
    assert no_change.modeled_incremental_revenue == pytest.approx(0.0)
    assert no_change.modeled_marginal_roas is None
    assert conn.execute(
        "SELECT (SELECT count(*) FROM ground_truth.params_daily), "
        "       (SELECT count(*) FROM marketing.ad_spend_daily), "
        "       (SELECT count(*) FROM ground_truth.decisions)"
    ).fetchone() == before
    conn.close()


def test_shadow_projection_obeys_envelope_and_capacity_economics(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "marketing-shadow-constraints.duckdb")
    run_tick(conn, 7, echo_sanity=False)
    planning_day = START_DATE + timedelta(days=7)
    unconstrained = project_weekly_spend_scale(
        conn,
        planning_day,
        weekly_ceiling=1_000_000.0,
        monthly_capacity=1_000_000.0,
    )
    assert unconstrained is not None
    ceiling = unconstrained.current_weekly_spend * 1.1
    envelope_limited = project_weekly_spend_scale(
        conn,
        planning_day,
        weekly_ceiling=ceiling,
        monthly_capacity=1_000_000.0,
    )
    capacity_limited = project_weekly_spend_scale(
        conn,
        planning_day,
        weekly_ceiling=1_000_000.0,
        monthly_capacity=1_000.0,
    )

    assert envelope_limited is not None
    assert envelope_limited.candidate_weekly_spend == pytest.approx(ceiling)
    assert envelope_limited.limiting_constraint == "ceo_envelope"
    assert capacity_limited is not None
    assert capacity_limited.candidate_weekly_spend == pytest.approx(
        unconstrained.candidate_weekly_spend
    )
    assert capacity_limited.modeled_incremental_sessions < (
        unconstrained.modeled_incremental_sessions
    )
    assert capacity_limited.modeled_marginal_roas < (
        unconstrained.modeled_marginal_roas
    )
    conn.close()


def test_shadow_projection_does_not_read_future_private_dm_events(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "marketing-shadow-private-events.duckdb")
    run_tick(conn, 7, echo_sanity=False)
    planning_day = START_DATE + timedelta(days=7)
    before = project_weekly_spend_scale(
        conn,
        planning_day,
        weekly_ceiling=1_000_000.0,
        monthly_capacity=1_000_000.0,
    )
    record_event(
        conn,
        "DME-FUTURE-PRIVATE-SHOCK",
        planning_day,
        {
            "event_type": "demand_shift",
            "start_date": (planning_day + timedelta(days=1)).isoformat(),
            "duration_days": 6,
            "demand_multiplier": 100.0,
        },
    )
    after = project_weekly_spend_scale(
        conn,
        planning_day,
        weekly_ceiling=1_000_000.0,
        monthly_capacity=1_000_000.0,
    )

    assert after == before
    conn.close()


def test_shadow_marginal_return_declines_after_saturation(tmp_path) -> None:
    conn = build_world(tmp_path, "marketing-shadow-saturation.duckdb")
    run_tick(conn, 7, echo_sanity=False)
    planning_day = START_DATE + timedelta(days=7)
    _set_marketing_plan(conn, planning_day, 2_100.0)
    low = project_weekly_spend_scale(
        conn,
        planning_day,
        monthly_capacity=10_000_000.0,
    )
    _set_marketing_plan(conn, planning_day, 210_000.0)
    high = project_weekly_spend_scale(
        conn,
        planning_day,
        monthly_capacity=10_000_000.0,
    )

    assert low is not None and low.modeled_marginal_roas is not None
    assert high is not None and high.modeled_marginal_roas is not None
    assert high.modeled_marginal_roas < low.modeled_marginal_roas
    conn.close()


def test_marketing_and_ceo_briefings_distinguish_run_rate_and_marginal_roas(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "marketing-budget-briefings.duckdb")
    run_tick(conn, 2, echo_sanity=False)
    briefing_day = START_DATE + timedelta(days=2)
    _record_ceo_envelope(conn, briefing_day, 40_000.0)
    acquisition = trailing_acquisition_performance(conn, briefing_day)
    assert acquisition.realized_roas is not None
    assert acquisition.stockout_adjusted_conversion is not None
    assert acquisition.stockout_adjusted_roas is not None
    assert 0.0 <= acquisition.weighted_stockout_share <= 1.0

    marketing = render_marketing(conn, briefing_day)
    ceo = render_ceo(conn, briefing_day)

    for briefing in (marketing, ceo):
        assert "monthly run-rate" in briefing
        assert "$40,000/month" in briefing
        assert "$9,333/week" in briefing
        assert "blended attributed ROAS" in briefing
        assert "marginal ROAS" in briefing
        assert "Availability-adjusted acquisition diagnostic" in briefing
        assert "Realized conversion" in briefing
        assert "stockout-adjusted ROAS" in briefing
        assert "Weighted stockout exposure" in briefing
        assert "not a balance" in briefing
        assert "Advisory only" in briefing
    conn.close()


def test_high_return_room_inside_the_envelope_cannot_be_silently_omitted(
    tmp_path,
) -> None:
    conn, review_day = _high_opportunity_world(
        tmp_path, "marketing-required-disposition.duckdb"
    )
    silent_hold = _paid_plan(700.0)

    review = marketing_review.review(conn, review_day, silent_hold)
    check = preflight.preflight_plan(
        conn, settings(), review_day, "marketing", silent_hold
    )

    assert review.current_weekly_spend == pytest.approx(2_100.0)
    assert review.projection is not None
    assert review.projection.modeled_marginal_roas is not None
    assert review.projection.modeled_marginal_roas >= (
        marketing_review.MARGINAL_ROAS_HURDLE
    )
    assert review.budget.weekly_headroom is not None
    assert review.budget.weekly_headroom > 0
    assert review.scale_opportunity
    assert [diagnostic.code for diagnostic in check.material] == [
        "marketing_scale_opportunity_undispositioned"
    ]
    conn.close()


def test_managed_capacity_supports_a_matching_hold_disposition(tmp_path) -> None:
    conn, review_day = _high_opportunity_world(
        tmp_path, "marketing-managed-capacity-disposition.duckdb"
    )
    conn.execute(
        "UPDATE hr.department_load_daily SET capacity = 100 "
        "WHERE department_id = 'DEPT-MARKETING' AND sim_date = ?",
        [review_day - timedelta(days=1)],
    )
    hold = _paid_plan(
        700.0,
        PaidSpendDisposition(
            action="hold",
            reason="managed_capacity",
            explanation="Keep the current plan while managed-spend capacity binds.",
        ),
    )

    review = marketing_review.review(conn, review_day, hold)
    check = preflight.preflight_plan(
        conn, settings(), review_day, "marketing", hold
    )

    assert review.budget.team_monthly_capacity == 100.0
    assert review.disposition_supported
    assert not check.material
    conn.close()


def test_scale_and_accepted_hold_pass_while_contradictory_dispositions_fail(
    tmp_path,
) -> None:
    conn, review_day = _high_opportunity_world(
        tmp_path, "marketing-disposition-contract.duckdb"
    )
    scale = _paid_plan(
        840.0,
        PaidSpendDisposition(
            action="scale",
            reason="modeled_marginal_return",
            explanation="Accept the modeled 20% scale step inside the envelope.",
        ),
    )
    accepted_hold = _paid_plan(
        700.0,
        PaidSpendDisposition(
            action="hold",
            reason="accepted_opportunity_cost",
            explanation=(
                "Keep the current plan and explicitly accept the modeled "
                "incremental contribution forgone this week."
            ),
        ),
    )

    for plan in (scale, accepted_hold):
        result = marketing_review.review(conn, review_day, plan)
        check = preflight.preflight_plan(
            conn, settings(), review_day, "marketing", plan
        )
        assert result.disposition_supported
        assert not check.material

    flat_but_claimed_scale = _paid_plan(
        700.0,
        PaidSpendDisposition(
            action="scale",
            reason="modeled_marginal_return",
            explanation="Claim scale without changing executable spend.",
        ),
    )
    scaled_but_claimed_hold = _paid_plan(
        840.0,
        PaidSpendDisposition(
            action="hold",
            reason="accepted_opportunity_cost",
            explanation="Claim a hold while increasing executable spend.",
        ),
    )
    for plan in (flat_but_claimed_scale, scaled_but_claimed_hold):
        check = preflight.preflight_plan(
            conn, settings(), review_day, "marketing", plan
        )
        assert [diagnostic.code for diagnostic in check.material] == [
            "unsupported_paid_spend_disposition"
        ]

    with pytest.raises(ValidationError, match="not a valid reason to scale"):
        PaidSpendDisposition(
            action="scale",
            reason="accepted_opportunity_cost",
            explanation="The reason contradicts the declared action.",
        )
    conn.close()


def test_sub_dollar_rounding_does_not_invalidate_a_hold(tmp_path) -> None:
    conn, review_day = _high_opportunity_world(
        tmp_path,
        "marketing-hold-rounding.duckdb",
    )
    try:
        standing = marketing_review.review(
            conn,
            review_day,
            _paid_plan(700.0),
        ).current_weekly_spend
        plan = MarketingPlan(
            spend_by_channel={"paid_search": standing - 0.21},
            paid_spend_disposition=PaidSpendDisposition(
                action="hold",
                reason="accepted_opportunity_cost",
                explanation="Hold the standing plan after currency rounding.",
            ),
            promos=[],
            rationale="Hold paid spend.",
            memo_summary="Held paid spend.",
        )

        result = preflight.preflight_plan(
            conn,
            settings(),
            review_day,
            "marketing",
            plan,
        )

        assert not any(
            item.code == "unsupported_paid_spend_disposition"
            for item in result.material
        )
    finally:
        conn.close()


@pytest.mark.parametrize("monthly_envelope", [0.0, 3_000.0])
def test_envelope_below_standing_spend_requires_and_executes_a_reduction(
    tmp_path,
    monthly_envelope: float,
) -> None:
    conn = build_world(
        tmp_path,
        f"marketing-envelope-reduction-{int(monthly_envelope)}.duckdb",
    )
    _set_marketing_plan(conn, START_DATE, 2_100.0)
    run_tick(conn, 7, echo_sanity=False)
    review_day = START_DATE + timedelta(days=7)
    _record_ceo_envelope(conn, review_day, monthly_envelope)

    omitted = _paid_plan(700.0)
    omitted_check = preflight.preflight_plan(
        conn, settings(), review_day, "marketing", omitted
    )
    assert [item.code for item in omitted_check.material] == [
        "marketing_envelope_reduction_undispositioned"
    ]

    reduction = _paid_plan(
        700.0,
        PaidSpendDisposition(
            action="reduce",
            reason="ceo_envelope",
            explanation="Execute the lower CEO-authorized weekly ceiling.",
        ),
    )
    review = marketing_review.review(conn, review_day, reduction)
    assert review.envelope_reduction_required
    assert review.disposition_supported
    record_decision(conn, review_day, "marketing", reduction, llm_call_id=None)
    weekly_actions.apply_marketing(conn, review_day, reduction)
    expected = monthly_envelope * 7.0 / 30.0
    payload = json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.decisions "
            "WHERE decision_id = ?",
            [f"DEC-{review_day:%Y%m%d}-marketing"],
        ).fetchone()[0]
    )
    assert sum(payload["spend_by_channel"].values()) == pytest.approx(
        expected, abs=0.02
    )
    persisted = conn.execute(
        "SELECT action, reason_code, applied_weekly_spend, "
        "disposition_supported FROM marketing.spend_planning_reviews "
        "WHERE sim_date = ?",
        [review_day],
    ).fetchone()
    assert persisted[:2] == ("reduce", "ceo_envelope")
    assert float(persisted[2]) == pytest.approx(expected, abs=0.02)
    assert persisted[3] is True
    conn.close()


def test_review_keeps_the_predecision_baseline_and_persists_idempotently(
    tmp_path,
) -> None:
    conn, review_day = _high_opportunity_world(
        tmp_path, "marketing-review-persistence.duckdb"
    )
    plan = _paid_plan(
        840.0,
        PaidSpendDisposition(
            action="scale",
            reason="modeled_marginal_return",
            explanation="Take the complete modeled scale step.",
        ),
    )
    before_recording = marketing_review.review(conn, review_day, plan)
    decision_id = record_decision(
        conn, review_day, "marketing", plan, llm_call_id=None
    )

    after_recording = marketing_review.review(conn, review_day, plan)
    assert after_recording == before_recording
    assert after_recording.current_weekly_spend == pytest.approx(2_100.0)
    assert after_recording.requested_weekly_spend == pytest.approx(2_520.0)

    weekly_actions.apply_marketing(conn, review_day, plan)
    first = conn.execute(
        "SELECT action, reason_code, explanation, current_weekly_spend, "
        "requested_weekly_spend, applied_weekly_spend, weekly_ceiling, "
        "scale_candidate_weekly, modeled_incremental_revenue, "
        "modeled_marginal_roas, limiting_constraint, scale_opportunity, "
        "disposition_supported, detail "
        "FROM marketing.spend_planning_reviews WHERE decision_id = ?",
        [decision_id],
    ).fetchone()
    weekly_actions.apply_marketing(conn, review_day, plan)
    second = conn.execute(
        "SELECT action, reason_code, explanation, current_weekly_spend, "
        "requested_weekly_spend, applied_weekly_spend, weekly_ceiling, "
        "scale_candidate_weekly, modeled_incremental_revenue, "
        "modeled_marginal_roas, limiting_constraint, scale_opportunity, "
        "disposition_supported, detail "
        "FROM marketing.spend_planning_reviews WHERE decision_id = ?",
        [decision_id],
    ).fetchone()

    assert first == second
    assert conn.execute(
        "SELECT count(*) FROM marketing.spend_planning_reviews WHERE decision_id = ?",
        [decision_id],
    ).fetchone()[0] == 1
    assert first is not None
    assert first[:3] == (
        "scale",
        "modeled_marginal_return",
        "Take the complete modeled scale step.",
    )
    assert float(first[3]) == pytest.approx(2_100.0)
    assert float(first[4]) == pytest.approx(2_520.0)
    assert float(first[5]) == pytest.approx(2_520.0)
    assert float(first[7]) == pytest.approx(2_520.0)
    assert float(first[8]) > 0
    assert float(first[9]) >= marketing_review.MARGINAL_ROAS_HURDLE
    assert first[10] == "shadow_scale_step"
    assert first[11:13] == (True, True)
    detail = json.loads(first[13])
    assert detail["hurdle_roas"] == marketing_review.MARGINAL_ROAS_HURDLE
    assert detail["monthly_envelope"] == 1_000_000.0
    conn.close()


def test_first_day_recorded_draft_does_not_become_its_own_baseline(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "marketing-first-day-baseline.duckdb")
    _record_ceo_envelope(conn, START_DATE, 1_000_000.0)
    plan = _paid_plan(50_000.0)

    before = marketing_review.review(conn, START_DATE, plan)
    record_decision(conn, START_DATE, "marketing", plan, llm_call_id=None)
    after = marketing_review.review(conn, START_DATE, plan)

    assert after.current_weekly_spend == pytest.approx(
        before.current_weekly_spend
    )
    assert after.current_weekly_spend != pytest.approx(150_000.0)
    assert after.projection == before.projection
    conn.close()


def test_paid_contribution_is_the_default_and_legacy_roas_still_grades(
    tmp_path,
) -> None:
    conn = init_db(tmp_path / "marketing-kpi.duckdb")
    low_scale_day = date(2026, 1, 10)
    high_scale_day = low_scale_day + timedelta(days=1)
    conn.executemany(
        "INSERT INTO marketing.ad_spend_daily "
        "(sim_date, channel, spend, attributed_revenue) VALUES (?, ?, ?, ?)",
        [
            (low_scale_day, "paid_search", 100.0, 1_000.0),
            (high_scale_day, "paid_social", 10_000.0, 30_000.0),
        ],
    )

    contribution = department_kpis.METRICS["marketing_paid_contribution"]
    legacy_roas = department_kpis.METRICS["marketing_roas"]
    low_absolute = contribution.evaluate(
        conn, low_scale_day, high_scale_day
    )
    high_absolute = contribution.evaluate(
        conn, high_scale_day, high_scale_day + timedelta(days=1)
    )
    assert low_absolute == pytest.approx(1_000.0 / 1.5 - 100.0)
    assert high_absolute == pytest.approx(30_000.0 / 1.5 - 10_000.0)
    assert high_absolute > low_absolute
    assert legacy_roas.evaluate(
        conn, low_scale_day, high_scale_day
    ) > legacy_roas.evaluate(
        conn, high_scale_day, high_scale_day + timedelta(days=1)
    )

    department_kpis.set_targets(conn, date(2026, 4, 1), [])
    default_key = conn.execute(
        "SELECT metric_key FROM comms.department_kpis "
        "WHERE fiscal_quarter = ? AND department_id = 'DEPT-MARKETING'",
        [fiscal_quarter(date(2026, 4, 1))],
    ).fetchone()[0]
    assert default_key == "marketing_paid_contribution"

    conn.execute(
        "INSERT INTO comms.department_kpis "
        "(kpi_id, sim_date, fiscal_quarter, department_id, metric_key, target, "
        "target_source, verdict) VALUES "
        "('KPI-LEGACY-MARKETING-ROAS', DATE '2026-01-01', '2026-Q1', "
        "'DEPT-MARKETING', 'marketing_roas', 3.0, 'ceo', 'pending')"
    )
    department_kpis.grade_previous_quarter(conn, date(2026, 4, 1))
    legacy = conn.execute(
        "SELECT metric_key, actual, verdict FROM comms.department_kpis "
        "WHERE kpi_id = 'KPI-LEGACY-MARKETING-ROAS'"
    ).fetchone()
    assert legacy[0] == "marketing_roas"
    assert float(legacy[1]) == pytest.approx(31_000.0 / 10_100.0)
    assert legacy[2] == "hit"
    conn.close()
