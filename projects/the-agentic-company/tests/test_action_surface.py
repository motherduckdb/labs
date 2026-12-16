from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from agentic_company.agents import negotiation
from agentic_company.agents.departments import (
    _apply_ceo,
    _apply_product,
    _apply_sales,
    _create_product_variant,
)
from agentic_company.agents.schemas import (
    CEODecision,
    DMWeeklyTurn,
    FinancePlan,
    LineReviewOutcome,
    MarketingPlan,
    ProductPlan,
    SalesPlan,
    SupplyPlan,
    SupplierQuote,
    WarehousePlan,
)
from agentic_company.agents.sales_actions import WEEKS_PER_MONTH
from agentic_company.db.migrate import init_db
from agentic_company.engine.params import resolve_params
from agentic_company.endstates import BoardMemo
from agentic_company.simulation import run_tick

from fixtures import seed_fixture_world


# This is the maintained audit register. Narrative/reporting fields are
# intentionally classified separately; every other schema field must have a
# consumer that changes a parameter, document, or physical state.
ACTION_FIELDS = {
    "CEODecision": {
        "budget_envelopes", "launch_approvals", "launch_rejections",
        "capex_authorizations", "capex_approvals", "facility_action",
        "facility_action_pallets", "headcount_requests",
        "headcount_reductions", "exception_dispositions",
        "cx_refund_leniency",
    },
    "SalesPlan": {
        "account_commitments",
        "account_pursuits",
        "channel_forecasts",
        "commitment_renegotiations",
    },
    "ProductPlan": {
        "sku_forecasts", "platform_proposals", "platform_review",
        "product_variant_proposals", "discontinuations",
    },
    "MarketingPlan": {
        "spend_by_channel", "paid_spend_disposition", "promos",
        "email_sends_per_week",
    },
    "SupplyPlan": {
        "purchase_orders", "replenishment_dispositions",
        "reorder_point_updates", "liquidation_proposals",
        "cancel_purchase_order_ids",
        "expedite_purchase_order_ids", "exception_dispositions",
        "second_source_requests",
    },
    "WarehousePlan": {"shifts", "ship_speed_target_days"},
    "FinancePlan": {
        "inventory_otb", "approved_po_ids", "denied_po_ids", "approved_req_ids",
        "denied_req_ids", "loan_request", "covenant_dispositions",
        "exception_dispositions", "payables_terms_requests",
        "capital_raise_request", "approved_reduction_ids",
        "denied_reduction_ids", "exposure_overrides", "recovery_otb",
        "principal_prepayments",
    },
}

DESCRIPTIVE_FIELDS = {
    "CEODecision": {"quarterly_goal"},
    "SalesPlan": {"at_risk_accounts"},
    "ProductPlan": {"market_gap_notes"},
    "MarketingPlan": set(),
    "SupplyPlan": set(),
    "WarehousePlan": {"escalations"},
    "FinancePlan": {"cash_notes"},
}

# Fields no provider sees any more. They stay parseable so a pre-migration
# checkpoint replays, and their intent now travels on the field named here.
LEGACY_FIELDS = {
    "SupplyPlan": {"expedite_skus"},          # PlannedPO.freight = "air"
    "WarehousePlan": {                        # CEODecision.facility_action
        "facility_action",
        "facility_action_pallets",
        # schemas.RECEIVING_PRIORITY_MODE
        "receiving_priority_policy",
        "receiving_priority",
    },
}

# Deterministic values the applier resolves and writes onto the decision row so
# `resolve_params` can read them. No provider authors these.
FORMULA_FIELDS = {
    "SupplyPlan": {
        "reorder_point_baseline", "replenishment_review_complete",
        "replenishment_review_version",
    },
    # The warehouse applier writes its facility verdict back onto whichever
    # payload carried the action, so the permanent-expansion commitment
    # survives a replay and the recorded decision still parses.
    "CEODecision": {"facility_action_result"},
    "WarehousePlan": {"facility_action_result"},
}

# The ask as the provider made it, kept by the applier because the effective
# value it writes onto the decision row overwrites the field it arrived in.
REQUESTED_FIELDS = {
    "MarketingPlan": {"requested_spend_by_channel"},
    "SupplyPlan": {"requested_reorder_point_updates"},
}

MODELS = [
    CEODecision, SalesPlan, ProductPlan, MarketingPlan,
    SupplyPlan, WarehousePlan, FinancePlan,
]

COMMON_DECISION_CONTEXT_FIELDS = {"rationale", "memo_summary", "journal"}


def test_dm_event_type_is_restored_only_from_a_unique_shape():
    turn = DMWeeklyTurn.model_validate(
        {
            "market_commentary": "A factory shock is visible.",
            "events": [
                {
                    "start_date": "2026-04-13",
                    "duration_days": 14,
                    "narrative": "Factory power rationing.",
                    "supplier_id": "SUP-002",
                    "severity": 0.5,
                    "capacity_multiplier": 0.7,
                    "lead_time_delta_days": 12,
                }
            ],
        }
    )
    assert turn.events[0].event_type == "supplier_disruption"

    with pytest.raises(ValueError):
        DMWeeklyTurn.model_validate(
            {
                "market_commentary": "An untyped object stays rejected.",
                "events": [
                    {
                        "start_date": "2026-04-13",
                        "duration_days": 14,
                        "narrative": "No unique event signature.",
                    }
                ],
            }
        )


@pytest.mark.parametrize(
    ("model", "payload", "action", "field_name"),
    [
        (
            ProductPlan,
            {
                "rationale": "I am pruning the tail.",
                "memo_summary": "We are discontinuing SKU-0402 immediately.",
            },
            "discontinuation",
            "discontinuations",
        ),
        (
            SupplyPlan,
            {
                "rationale": "I am aggressively liquidating SKU-0701.",
                "memo_summary": "Dead stock is being cleared.",
            },
            "inventory liquidation",
            "liquidation_proposals",
        ),
        (
            MarketingPlan,
            {
                "rationale": "I am implementing a 15% sitewide promotion.",
                "memo_summary": "The promotion begins now.",
                "promos": [],
                "email_sends_per_week": 1,
            },
            "promotion",
            "promos",
        ),
    ],
)
def test_action_prose_without_its_typed_field_is_reported_not_rejected(
    model, payload, action, field_name
):
    """Style cannot stop the line, but the mismatch stays visible."""
    plan = model.model_validate(payload)

    [mismatch] = plan.prose_action_mismatches()
    assert mismatch.action == action
    assert mismatch.fields == (field_name,)


def test_email_cadence_prose_no_longer_fails_the_plan_at_parse_time():
    """The cadence is a formula; a stale prose number is an audit finding.

    Rejecting the plan cost a full repair round trip for a sentence that
    executes nothing, so the mismatch is left to the post-hoc memo gate.
    """
    plan = MarketingPlan.model_validate(
        {
            "rationale": "I am increasing email cadence to 3x/week.",
            "memo_summary": "Email moves to 3x weekly.",
            "promos": [],
            "email_sends_per_week": 1,
        }
    )
    assert plan.email_sends_per_week == 1


def test_promised_shift_count_without_the_typed_override_is_reported():
    """The derived schedule is a real answer, but not the promised one.

    An unset `shifts` runs whatever the ERP derives from backlog, so prose that
    commits to a specific count has to name the field or it executes nothing.
    """
    plan = WarehousePlan(
        rationale="We are moving to 3 shifts to clear the outbound backlog.",
        memo_summary="The dock moves to three shifts this week.",
    )

    [mismatch] = plan.prose_action_mismatches()
    assert mismatch.fields == ("shifts",)
    assert mismatch.claimed == "moving to 3 shifts"

    committed = plan.model_copy(update={"shifts": 3})
    assert committed.prose_action_mismatches() == []


@pytest.mark.parametrize(
    "rationale",
    [
        "We are considering a move to 3 shifts once containers land.",
        "We are deferring the move to 3 shifts until the queue doubles.",
        "We may move to 3 shifts if outbound stays above capacity.",
        # Ordinary dock narration, not a schedule commitment.
        "We are moving 4,000 units through receiving on the second shift.",
        "We are running the derived shift schedule and holding the crew flat.",
    ],
)
def test_hedged_or_narrated_shift_prose_is_not_a_shift_commitment(rationale):
    plan = WarehousePlan(
        rationale=rationale,
        memo_summary="Warehouse is on the standing schedule.",
    )

    assert plan.shifts is None
    assert plan.prose_action_mismatches() == []


def test_typed_action_mismatch_names_the_exact_offending_prose():
    plan = MarketingPlan(
        rationale="I am implementing a 15% sitewide promotion now.",
        memo_summary="The promotion starts this cadence.",
        promos=[],
        email_sends_per_week=1,
    )

    [mismatch] = plan.prose_action_mismatches()
    assert "matched prose" in mismatch.message
    assert "implementing a 15% sitewide promotion" in mismatch.message
    assert mismatch.claimed == "I am implementing a 15% sitewide promotion"


def test_marketing_response_must_explicitly_declare_promo_actions():
    with pytest.raises(ValueError, match="promos"):
        MarketingPlan(
            rationale="Holding acquisition levers flat.",
            memo_summary="No changes this cadence.",
            email_sends_per_week=1,
        )


def test_board_memo_cannot_claim_an_unexecuted_operating_action():
    with pytest.raises(ValueError):
        BoardMemo(
            subject="Quarter ahead",
            body="We are greenlighting a $50,000 tooling investment now.",
        )
    memo = BoardMemo(
        subject="Quarter ahead",
        body=(
            "Dead stock must change. I am asking the board to back an "
            "inventory-clearance goal for the next typed S&OP decision."
        ),
    )
    assert "asking the board" in memo.body


def test_ceo_authorized_role_reports_a_missing_typed_headcount_request():
    decision = CEODecision(
        rationale="Revenue is sliding, so we must invest in growth.",
        memo_summary=(
            "I have authorized a new Growth Marketing Manager role "
            "to reverse the decline."
        ),
        quarterly_goal="Restore growth.",
        cx_refund_leniency=0.5,
    )

    [mismatch] = decision.prose_action_mismatches()
    assert mismatch.fields == ("headcount_requests",)


def test_ceo_cash_position_is_not_mistaken_for_a_headcount_action():
    decision = CEODecision(
        rationale=(
            "We have $1.9M in dead stock and a healthy cash position. "
            "I am holding staffing flat this month."
        ),
        memo_summary="Cash position remains healthy; staffing is unchanged.",
        quarterly_goal="Restore growth without adding fixed cost.",
        cx_refund_leniency=0.5,
    )

    assert decision.headcount_requests == []
    assert decision.prose_action_mismatches() == []


def test_ceo_hiring_and_plural_requisitions_report_missing_typed_headcount():
    decision = CEODecision(
        rationale=(
            "I am tripling the marketing budget and hiring aggressive "
            "growth-focused headcount."
        ),
        memo_summary=(
            "I have opened new sales and marketing requisitions to drive volume."
        ),
        quarterly_goal="Restore growth.",
        cx_refund_leniency=0.5,
    )

    [mismatch] = decision.prose_action_mismatches()
    assert mismatch.fields == ("headcount_requests",)


def test_line_review_rejects_unrepresentable_terms():
    terms = negotiation.LineReviewTerms(
        skus=["SKU-0101"],
        doors_awarded=100,
        sku_door_awards=[{"sku": "SKU-0101", "doors": 100}],
    )
    with pytest.raises(ValueError):
        negotiation.LineReviewCompanyOpening(
            terms=terms,
            public_message="We will offer a 2% volume rebate after 15,000 units.",
        )
    with pytest.raises(ValueError):
        negotiation.LineReviewDMCounter(
            terms=terms,
            public_message="We require an inventory buy-back.",
            private_reasoning="The retailer wants its cash back.",
        )
    with pytest.raises(ValueError):
        negotiation.LineReviewTerms(
            skus=["SKU-0101"],
            doors_awarded=100,
            price_concession_pct=0.16,
        )
    with pytest.raises(ValueError):
        LineReviewOutcome(
            account_id="ACC-001",
            outcome="kept",
            narrative="The company will repurchase the old shelf stock.",
        )
    with pytest.raises(ValueError):
        LineReviewOutcome(
            account_id="ACC-001",
            outcome="reduced",
            skus_awarded=["SKU-0101", "SKU-0201"],
            doors_awarded=2_500,
            narrative=(
                "SKU-0101 remains in 1,850 doors while SKU-0201 falls to "
                "650 locations."
            ),
        )


def test_line_review_applies_sku_specific_price_concessions(tmp_path):
    conn = init_db(tmp_path / "line-review-pricing.duckdb")
    opening = seed_fixture_world(conn)
    rows = conn.execute(
        "SELECT sku, wholesale_price, doors FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND status = 'active' ORDER BY sku"
    ).fetchall()
    prices = {sku: price for sku, price, _doors in rows}
    total_doors = sum(doors for _sku, _price, doors in rows)
    outcome = LineReviewOutcome(
        account_id="ACC-001",
        outcome="kept",
        skus_awarded=list(prices),
        doors_awarded=total_doors,
        sku_door_awards=[
            {"sku": sku, "doors": doors}
            for sku, _price, doors in rows
        ],
        price_concession_pct=0.0,
        sku_price_concessions=[
            {"sku": "SKU-0101", "concession_pct": 0.10}
        ],
    )

    negotiation._apply_line_review(
        conn, date.fromordinal(opening.toordinal() + 1), outcome, "ACC-001"
    )

    after = dict(
        conn.execute(
            "SELECT sku, wholesale_price FROM wholesale.placements "
            "WHERE account_id = 'ACC-001' AND status = 'active'"
        ).fetchall()
    )
    assert float(after["SKU-0101"]) == pytest.approx(
        round(float(prices["SKU-0101"]) * 0.90, 2)
    )
    assert after["SKU-0102"] == prices["SKU-0102"]
    conn.close()


def test_line_review_applies_exact_sku_door_awards(tmp_path):
    conn = init_db(tmp_path / "line-review-doors.duckdb")
    opening = seed_fixture_world(conn)
    outcome = LineReviewOutcome(
        account_id="ACC-001",
        outcome="reduced",
        skus_awarded=["SKU-0101", "SKU-0201", "SKU-0103"],
        doors_awarded=2_820,
        sku_door_awards=[
            {"sku": "SKU-0101", "doors": 1_850},
            {"sku": "SKU-0201", "doors": 650},
            {"sku": "SKU-0103", "doors": 320},
        ],
    )

    negotiation._apply_line_review(
        conn, date.fromordinal(opening.toordinal() + 1), outcome, "ACC-001"
    )

    after = dict(
        conn.execute(
            "SELECT sku, doors FROM wholesale.placements "
            "WHERE account_id = 'ACC-001' AND status = 'active'"
        ).fetchall()
    )
    assert after == {"SKU-0101": 1_850, "SKU-0201": 650, "SKU-0103": 320}
    assert sum(after.values()) == outcome.doors_awarded
    conn.close()


def _current_line_review_outcome(
    conn,
    account_id: str = "ACC-001",
    *,
    concession_pct: float = 0.0,
) -> LineReviewOutcome:
    placements = conn.execute(
        "SELECT sku, sum(doors)::BIGINT FROM wholesale.placements "
        "WHERE account_id = ? AND coalesce(status, 'active') = 'active' "
        "GROUP BY sku ORDER BY sku",
        [account_id],
    ).fetchall()
    total_doors = sum(int(doors) for _sku, doors in placements)
    return LineReviewOutcome(
        account_id=account_id,
        outcome="kept",
        skus_awarded=[sku for sku, _doors in placements],
        doors_awarded=total_doors,
        sku_door_awards=[
            {"sku": sku, "doors": int(doors)} for sku, doors in placements
        ],
        price_concession_pct=concession_pct,
    )


def test_line_review_acceptance_cannot_rewrite_buyer_terms():
    terms = negotiation.LineReviewTerms(
        skus=["SKU-0101"],
        doors_awarded=100,
        sku_door_awards=[{"sku": "SKU-0101", "doors": 100}],
    )

    accepted = negotiation.LineReviewCompanyResponse(
        accept=True,
        counter_terms=None,
    )
    assert accepted.public_message == "Accept the buyer's typed terms exactly."
    with pytest.raises(ValueError, match="accepts the buyer's terms exactly"):
        negotiation.LineReviewCompanyResponse(
            accept=True,
            counter_terms=terms,
        )
    with pytest.raises(ValueError, match="must provide"):
        negotiation.LineReviewCompanyResponse(
            accept=False,
            counter_terms=None,
        )
    assert set(negotiation.LineReviewRuling.model_fields) == {
        "accept_company_counter",
        "private_reasoning",
    }


def test_line_review_versions_history_and_is_idempotent_and_non_compounding(
    tmp_path,
):
    conn = init_db(tmp_path / "line-review-lifecycle.duckdb")
    opening = seed_fixture_world(conn)
    first_day = opening + timedelta(days=1)
    outcome = _current_line_review_outcome(conn, concession_pct=0.10)
    original = {
        placement_id: (start_date, end_date)
        for placement_id, start_date, end_date in conn.execute(
            "SELECT placement_id, start_date, end_date "
            "FROM wholesale.placements WHERE account_id = 'ACC-001'"
        ).fetchall()
    }

    first = negotiation._apply_line_review(
        conn, first_day, outcome, "ACC-001"
    )

    assert first.applied
    ended = conn.execute(
        "SELECT placement_id, start_date, end_date, status "
        "FROM wholesale.placements WHERE placement_id IN "
        f"({','.join('?' for _ in original)})",
        list(original),
    ).fetchall()
    assert {
        placement_id: (start_date, end_date, status)
        for placement_id, start_date, end_date, status in ended
    } == {
        placement_id: (start_date, first_day - timedelta(days=1), "ended")
        for placement_id, (start_date, _end_date) in original.items()
    }
    active = conn.execute(
        "SELECT placement_id, sku, wholesale_price, base_wholesale_price "
        "FROM wholesale.placements WHERE account_id = 'ACC-001' "
        "AND status = 'active' ORDER BY sku"
    ).fetchall()
    assert len(active) == len(outcome.skus_awarded)
    assert not ({row[0] for row in active} & set(original))
    assert len({row[1] for row in active}) == len(active)
    assert all(
        float(price) == pytest.approx(round(float(base) * 0.90, 2))
        for _placement_id, _sku, price, base in active
    )

    row_count = conn.execute(
        "SELECT count(*) FROM wholesale.placements"
    ).fetchone()[0]
    repeated = negotiation._apply_line_review(
        conn, first_day, outcome, "ACC-001"
    )
    assert repeated.applied
    assert conn.execute(
        "SELECT count(*) FROM wholesale.placements"
    ).fetchone()[0] == row_count

    contract_end = conn.execute(
        "SELECT contract_end_date FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-001'"
    ).fetchone()[0]
    second_day = contract_end + timedelta(days=1)
    second_outcome = _current_line_review_outcome(conn, concession_pct=0.10)
    second = negotiation._apply_line_review(
        conn, second_day, second_outcome, "ACC-001"
    )
    assert second.applied
    repriced = conn.execute(
        "SELECT wholesale_price, base_wholesale_price "
        "FROM wholesale.placements WHERE account_id = 'ACC-001' "
        "AND status = 'active'"
    ).fetchall()
    assert all(
        float(price) == pytest.approx(round(float(base) * 0.90, 2))
        for price, base in repriced
    )
    conn.close()


def test_line_review_rejections_are_typed_and_inventory_neutral(tmp_path):
    conn = init_db(tmp_path / "line-review-rejections.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = opening + timedelta(days=1)
    before = conn.execute(
        "SELECT placement_id, status, end_date, wholesale_price "
        "FROM wholesale.placements ORDER BY placement_id"
    ).fetchall()
    outcome = _current_line_review_outcome(conn)
    mismatch = outcome.model_copy(update={"account_id": "ACC-002"})

    rejected = negotiation._apply_line_review(
        conn, sim_date, mismatch, "ACC-001"
    )

    assert rejected.application_outcome == "rejected"
    assert rejected.reason_code == negotiation.LineReviewReasonCode.ACCOUNT_MISMATCH
    assert conn.execute(
        "SELECT placement_id, status, end_date, wholesale_price "
        "FROM wholesale.placements ORDER BY placement_id"
    ).fetchall() == before
    assert conn.execute(
        "SELECT application_outcome, reason_code FROM wholesale.line_reviews "
        "WHERE line_review_id = ?",
        [rejected.review_id],
    ).fetchone() == ("rejected", "account_mismatch")

    unknown = LineReviewOutcome(
        account_id="ACC-001",
        outcome="won",
        skus_awarded=[*outcome.skus_awarded, "SKU-NOT-REAL"],
        doors_awarded=outcome.doors_awarded + 1,
        sku_door_awards=[
            *outcome.sku_door_awards,
            {"sku": "SKU-NOT-REAL", "doors": 1},
        ],
    )
    unknown_rejection = negotiation._apply_line_review(
        conn, sim_date + timedelta(days=1), unknown, "ACC-001"
    )
    assert (
        unknown_rejection.reason_code
        == negotiation.LineReviewReasonCode.UNKNOWN_SKU
    )
    assert conn.execute(
        "SELECT placement_id, status, end_date, wholesale_price "
        "FROM wholesale.placements ORDER BY placement_id"
    ).fetchall() == before
    conn.close()


def test_line_review_margin_floor_and_active_contract_block_mutation(tmp_path):
    conn = init_db(tmp_path / "line-review-guardrails.duckdb")
    opening = seed_fixture_world(conn)
    first_day = opening + timedelta(days=1)
    outcome = _current_line_review_outcome(conn)
    applied = negotiation._apply_line_review(
        conn, first_day, outcome, "ACC-001"
    )
    assert applied.applied
    after_first = conn.execute(
        "SELECT placement_id, status, end_date, wholesale_price "
        "FROM wholesale.placements ORDER BY placement_id"
    ).fetchall()

    premature = negotiation._apply_line_review(
        conn, first_day + timedelta(days=90), outcome, "ACC-001"
    )

    assert premature.reason_code == negotiation.LineReviewReasonCode.ACTIVE_CONTRACT
    assert conn.execute(
        "SELECT placement_id, status, end_date, wholesale_price "
        "FROM wholesale.placements ORDER BY placement_id"
    ).fetchall() == after_first

    contract_end = conn.execute(
        "SELECT contract_end_date FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-001'"
    ).fetchone()[0]
    conn.execute(
        "UPDATE catalog.skus SET unit_cost = 1000 "
        "WHERE sku IN (SELECT unnest(?::VARCHAR[]))",
        [outcome.skus_awarded],
    )
    margin_rejection = negotiation._apply_line_review(
        conn,
        contract_end + timedelta(days=1),
        _current_line_review_outcome(conn, concession_pct=0.15),
        "ACC-001",
    )
    assert (
        margin_rejection.reason_code
        == negotiation.LineReviewReasonCode.PRICE_BELOW_MARGIN_FLOOR
    )
    assert conn.execute(
        "SELECT placement_id, status, end_date, wholesale_price "
        "FROM wholesale.placements ORDER BY placement_id"
    ).fetchall() == after_first
    conn.close()


def test_every_decision_field_is_classified_as_action_or_description():
    for model in MODELS:
        # Shared reasoning/memory channels describe the decision context; they
        # never execute and therefore sit outside the per-model action register.
        declared = set(model.model_fields) - COMMON_DECISION_CONTEXT_FIELDS
        classified = (
            ACTION_FIELDS[model.__name__]
            | DESCRIPTIVE_FIELDS[model.__name__]
            | LEGACY_FIELDS.get(model.__name__, set())
            | FORMULA_FIELDS.get(model.__name__, set())
            | REQUESTED_FIELDS.get(model.__name__, set())
        )
        assert declared == classified, f"unclassified fields on {model.__name__}"


def test_factory_tooling_quote_is_variable_but_bounded():
    quote = SupplierQuote(
        supplier_id="SUP-TEST",
        sku="Test platform",
        unit_cost=18.0,
        tooling_cost=73_500.0,
        moq_units=1000,
        lead_time_days=45,
        narrative="Complex mold with tight tolerances.",
    )
    assert quote.tooling_cost == 73_500.0
    with pytest.raises(ValueError):
        SupplierQuote(
            supplier_id="SUP-TEST",
            sku="Test platform",
            unit_cost=18.0,
            tooling_cost=19_999.0,
            moq_units=1000,
            lead_time_days=45,
            narrative="Below the factory's tooling floor.",
        )


def test_sales_account_commitments_update_live_wholesale_placement(tmp_path):
    conn = init_db(tmp_path / "sales-actions.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    prior_target, contract_price, base_price = conn.execute(
        "SELECT weekly_sellthrough_target, wholesale_price, base_wholesale_price "
        "FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101' "
        "AND status = 'active'"
    ).fetchone()
    contract_fill = conn.execute(
        "SELECT fill_rate_requirement FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-001'"
    ).fetchone()[0]
    plan = SalesPlan(
        account_commitments=[
            {
                "account_id": "ACC-001",
                "sku": "SKU-0101",
                "committed_units": 777,
            }
        ],
        rationale="protect the core account",
        memo_summary="Updated the core commitment.",
    )

    _apply_sales(conn, sim_date, plan)

    assert conn.execute(
        "SELECT weekly_sellthrough_target, wholesale_price, base_wholesale_price "
        "FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101' "
        "AND status = 'active'"
    ).fetchone() == (
        round(777 / WEEKS_PER_MONTH),
        contract_price,
        base_price,
    )
    assert prior_target != round(777 / WEEKS_PER_MONTH)
    assert conn.execute(
        "SELECT fill_rate_requirement FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-001'"
    ).fetchone()[0] == contract_fill
    outcome, reason, correlation, detail = conn.execute(
        """
        SELECT outcome, reason_code, correlation_id, detail
        FROM workflow.events
        WHERE event_type = 'sales_account_commitment'
        """
    ).fetchone()
    assert (outcome, reason, correlation) == (
        "accepted",
        "applied",
        f"DEC-{sim_date:%Y%m%d}-sales",
    )
    event = json.loads(detail)
    assert event["account_id"] == "ACC-001"
    assert event["sku"] == "SKU-0101"
    assert event["requested_monthly_units"] == 777
    assert event["applied_weekly_units"] == round(777 / WEEKS_PER_MONTH)
    assert event["requested_price"] is None
    assert event["requested_fill_rate"] is None
    assert event["pricing_source"] == "active_contract"
    assert event["service_terms_source"] == "active_contract"
    assert event["applied_price"] == float(contract_price)
    assert event["applied_fill_rate"] == contract_fill
    assert event["applied_prices"] == [
        {
            "placement_id": event["placement_ids"][0],
            "sku": "SKU-0101",
            "applied_price": float(contract_price),
            "base_wholesale_price": float(base_price),
        }
    ]
    assert event["placement_ids"]
    conn.close()


def test_sales_account_commitment_rejection_is_typed_and_inventory_neutral(
    tmp_path,
):
    conn = init_db(tmp_path / "sales-rejection.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    before = conn.execute(
        "SELECT count(*), sum(weekly_sellthrough_target) "
        "FROM wholesale.placements"
    ).fetchone()
    plan = SalesPlan(
        account_commitments=[
            {
                "account_id": "ACC-NOT-REAL",
                "sku": "SKU-0101",
                "committed_units": 777,
            }
        ],
        rationale="attempt a commitment to an unavailable account",
        memo_summary="The ERP must reject this visibly.",
    )

    _apply_sales(conn, sim_date, plan)

    assert conn.execute(
        "SELECT count(*), sum(weekly_sellthrough_target) "
        "FROM wholesale.placements"
    ).fetchone() == before
    outcome, reason, correlation, detail = conn.execute(
        """
        SELECT outcome, reason_code, correlation_id, detail
        FROM workflow.events
        WHERE event_type = 'sales_account_commitment'
        """
    ).fetchone()
    assert (outcome, reason, correlation) == (
        "rejected",
        "unknown_account",
        f"DEC-{sim_date:%Y%m%d}-sales",
    )
    event = json.loads(detail)
    assert event["account_id"] == "ACC-NOT-REAL"
    assert event["sku"] == "SKU-0101"
    assert event["requested_monthly_units"] == 777
    assert event["applied_weekly_units"] == 0
    assert event["placement_ids"] == []
    conn.close()


def test_sales_briefing_shows_applied_and_rejected_commitment_outcomes(tmp_path):
    from agentic_company.agents.dashboard_sales import render_sales

    conn = init_db(tmp_path / "sales-outcome-feedback.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    plan = SalesPlan(
        account_commitments=[
            {
                "account_id": "ACC-001",
                "sku": "SKU-0101",
                "committed_units": 777,
            },
            {
                "account_id": "ACC-NOT-REAL",
                "sku": "SKU-0101",
                "committed_units": 500,
            },
        ],
        rationale="test both ERP commitment outcomes",
        memo_summary="One commitment applies and one is rejected.",
    )
    _apply_sales(conn, sim_date, plan)

    briefing = render_sales(conn, sim_date + date.resolution)

    assert "## Outcomes from your prior account commitments" in briefing
    assert (
        f"| SALES-COMMIT-{sim_date:%Y%m%d}-0000 | "
        "ACC-001 / SKU-0101 | accepted / applied |"
    ) in briefing
    assert (
        f"| SALES-COMMIT-{sim_date:%Y%m%d}-0001 | "
        "ACC-NOT-REAL / SKU-0101 | rejected / unknown_account |"
    ) in briefing
    assert "monthly units 777 → weekly units" in briefing
    assert "pricing active_contract:" in briefing
    assert "commitments may set volume only" in briefing
    conn.close()


def test_account_wide_commitment_distributes_units_and_preserves_contract(tmp_path):
    conn = init_db(tmp_path / "sales-account-wide.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    contract_fill = conn.execute(
        "SELECT fill_rate_requirement FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-001'"
    ).fetchone()[0]
    placement_ids = [
        row[0]
        for row in conn.execute(
            "SELECT placement_id FROM wholesale.placements "
            "WHERE account_id = 'ACC-001' AND status = 'active' "
            "ORDER BY placement_id LIMIT 2"
        ).fetchall()
    ]
    conn.execute(
        "UPDATE wholesale.placements SET wholesale_price = 92.0 "
        "WHERE placement_id = ?",
        [placement_ids[0]],
    )
    conn.execute(
        "UPDATE wholesale.placements SET wholesale_price = 96.0 "
        "WHERE placement_id = ?",
        [placement_ids[1]],
    )
    placement_count = conn.execute(
        "SELECT count(*) FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND status = 'active'"
    ).fetchone()[0]
    prices_before = conn.execute(
        "SELECT placement_id, wholesale_price, base_wholesale_price "
        "FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND status = 'active' ORDER BY placement_id"
    ).fetchall()
    plan = SalesPlan(
        account_commitments=[
            {
                "account_id": "ACC-001",
                "sku": None,
                "committed_units": 12_345,
            }
        ],
        rationale="set the total account plan without rewriting its contract",
        memo_summary="Set a 12,345-unit account commitment.",
    )

    _apply_sales(conn, sim_date, plan)

    assert conn.execute(
        "SELECT sum(weekly_sellthrough_target) FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND status = 'active'"
    ).fetchone()[0] == round(12_345 / WEEKS_PER_MONTH)
    assert conn.execute(
        "SELECT placement_id, wholesale_price, base_wholesale_price "
        "FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND status = 'active' ORDER BY placement_id"
    ).fetchall() == prices_before
    assert placement_count > 1
    assert conn.execute(
        "SELECT fill_rate_requirement FROM wholesale.retail_accounts "
        "WHERE account_id = 'ACC-001'"
    ).fetchone()[0] == contract_fill
    event = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'sales_account_commitment'"
        ).fetchone()[0]
    )
    assert event["pricing_source"] == "active_contract"
    assert event["service_terms_source"] == "active_contract"
    assert event["applied_price"] is None
    event_prices = {
        item["placement_id"]: (
            item["applied_price"],
            item["base_wholesale_price"],
        )
        for item in event["applied_prices"]
    }
    assert event_prices == {
        placement_id: (float(price), float(base))
        for placement_id, price, base in prices_before
    }
    conn.close()


def test_legacy_sales_contract_overrides_are_rejected_and_feed_next_briefing(
    tmp_path,
):
    from agentic_company.agents.dashboard_sales import render_sales

    conn = init_db(tmp_path / "sales-contract-authority.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = opening + date.resolution
    placements_before = conn.execute(
        "SELECT placement_id, weekly_sellthrough_target, wholesale_price, "
        "       base_wholesale_price, status, end_date "
        "FROM wholesale.placements ORDER BY placement_id"
    ).fetchall()
    fill_before = conn.execute(
        "SELECT account_id, fill_rate_requirement "
        "FROM wholesale.retail_accounts ORDER BY account_id"
    ).fetchall()
    plan = SalesPlan(
        account_commitments=[
            {
                "account_id": "ACC-001",
                "sku": "SKU-0101",
                "committed_units": 777,
                "committed_price": 100.0,
            },
            {
                "account_id": "ACC-001",
                "sku": "SKU-0102",
                "committed_units": 555,
                "fill_rate_promise": 0.999,
            },
        ],
        rationale="exercise compatibility rejections",
        memo_summary="Legacy contract overrides must be rejected.",
    )

    _apply_sales(conn, sim_date, plan)

    assert conn.execute(
        "SELECT placement_id, weekly_sellthrough_target, wholesale_price, "
        "       base_wholesale_price, status, end_date "
        "FROM wholesale.placements ORDER BY placement_id"
    ).fetchall() == placements_before
    assert conn.execute(
        "SELECT account_id, fill_rate_requirement "
        "FROM wholesale.retail_accounts ORDER BY account_id"
    ).fetchall() == fill_before
    outcomes = conn.execute(
        "SELECT document_id, outcome, reason_code, detail "
        "FROM workflow.events WHERE event_type = 'sales_account_commitment' "
        "ORDER BY document_id"
    ).fetchall()
    assert [(row[0], row[1], row[2]) for row in outcomes] == [
        (
            f"SALES-COMMIT-{sim_date:%Y%m%d}-0000",
            "rejected",
            "agent_pricing_not_allowed",
        ),
        (
            f"SALES-COMMIT-{sim_date:%Y%m%d}-0001",
            "rejected",
            "agent_service_terms_not_allowed",
        ),
    ]
    price_detail = json.loads(outcomes[0][3])
    fill_detail = json.loads(outcomes[1][3])
    assert price_detail["requested_price"] == 100.0
    assert fill_detail["requested_fill_rate"] == 0.999
    assert price_detail["placement_ids"] == []
    assert fill_detail["placement_ids"] == []

    briefing = render_sales(conn, sim_date + date.resolution)
    assert (
        f"SALES-COMMIT-{sim_date:%Y%m%d}-0000 | ACC-001 / SKU-0101 | "
        "rejected / agent_pricing_not_allowed"
    ) in briefing
    assert "agent override $100.00 rejected" in briefing
    assert (
        f"SALES-COMMIT-{sim_date:%Y%m%d}-0001 | ACC-001 / SKU-0102 | "
        "rejected / agent_service_terms_not_allowed"
    ) in briefing
    assert "requested override 99.9% rejected" in briefing
    conn.close()


def test_product_variant_handler_accepts_an_unambiguous_sibling_sku_reference(tmp_path):
    conn = init_db(tmp_path / "variant-sku-reference.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    product_id = conn.execute(
        "SELECT product_id FROM catalog.skus WHERE sku = 'SKU-0101'"
    ).fetchone()[0]

    created = _create_product_variant(
        conn,
        sim_date,
        "SKU-0101",
        "Acceptance Blue",
        {"target_price": 88.0},
    )

    assert created is not None
    assert conn.execute(
        "SELECT product_id FROM catalog.skus WHERE sku = ?", [created]
    ).fetchone()[0] == product_id
    conn.close()


def test_product_discontinuations_persist_and_render_applied_and_rejected_outcomes(
    tmp_path,
):
    from agentic_company.agents.dashboard_product import render_product

    conn = init_db(tmp_path / "product-discontinuation-outcomes.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    plan = ProductPlan(
        discontinuations=["SKU-0202", "SKU-NOT-REAL"],
        rationale="Discontinue the dead line and test an unavailable identifier.",
        memo_summary="Discontinuing SKU-0202; the ERP will rule on both requests.",
    )

    _apply_product(conn, sim_date, plan)

    assert conn.execute(
        "SELECT is_active, discontinued_date FROM catalog.skus "
        "WHERE sku = 'SKU-0202'"
    ).fetchone() == (False, sim_date)
    assert conn.execute(
        """
        SELECT document_id, outcome, reason_code,
               json_extract_string(detail, '$.sku')
        FROM workflow.events
        WHERE event_type = 'sku_discontinuation'
        ORDER BY event_id
        """
    ).fetchall() == [
        (
            f"SKU-DISCONTINUE-{sim_date:%Y%m%d}-0001",
            "accepted",
            "applied",
            "SKU-0202",
        ),
        (
            f"SKU-DISCONTINUE-{sim_date:%Y%m%d}-0002",
            "rejected",
            "unknown_sku",
            "SKU-NOT-REAL",
        ),
    ]

    briefing = render_product(conn, sim_date + date.resolution)
    assert "## Outcomes from your prior discontinuation requests" in briefing
    assert (
        f"| SKU-DISCONTINUE-{sim_date:%Y%m%d}-0001 | SKU-0202 | "
        "accepted / applied |"
    ) in briefing
    assert (
        f"| SKU-DISCONTINUE-{sim_date:%Y%m%d}-0002 | SKU-NOT-REAL | "
        "rejected / unknown_sku |"
    ) in briefing
    conn.close()


def test_product_discontinuation_blockers_are_exact_in_the_next_briefing(tmp_path):
    from agentic_company.agents.dashboard_product import render_product

    conn = init_db(tmp_path / "product-discontinuation-blockers.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    plan = ProductPlan(
        discontinuations=["SKU-0101"],
        rationale="Request an immediate discontinuation for ERP review.",
        memo_summary="The ERP will rule on SKU-0101's live obligations.",
    )

    _apply_product(conn, sim_date, plan)

    assert conn.execute(
        "SELECT is_active, discontinued_date FROM catalog.skus "
        "WHERE sku = 'SKU-0101'"
    ).fetchone() == (True, None)
    event = conn.execute(
        """
        SELECT outcome, reason_code,
               json_extract_string(detail, '$.active_placement_ids')
        FROM workflow.events
        WHERE event_type = 'sku_discontinuation'
        """
    ).fetchone()
    assert event == (
        "rejected",
        "operational_commitments_open",
        '["PLC-001-0101","PLC-002-0101"]',
    )

    briefing = render_product(conn, sim_date + date.resolution)
    assert (
        f"| SKU-DISCONTINUE-{sim_date:%Y%m%d}-0001 | SKU-0101 | "
        "rejected / operational_commitments_open |"
    ) in briefing
    assert "active placements 2" in briefing
    assert '["PLC-001-0101","PLC-002-0101"]' in briefing
    assert "Resolve or explicitly wind down every listed obligation" in briefing
    conn.close()


def test_ceo_launch_rulings_persist_and_render_applied_and_rejected_outcomes(
    tmp_path,
):
    from agentic_company.agents.dashboard_ceo import render_ceo

    conn = init_db(tmp_path / "launch-ruling-outcomes.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    product_id = conn.execute(
        "SELECT product_id FROM catalog.skus WHERE sku = 'SKU-0101'"
    ).fetchone()[0]
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES ('DEC-PRIOR-PRODUCT', ?, 'product', 'product_plan', ?, '', '')
        """,
        [
            sim_date - date.resolution,
            json.dumps(
                {
                    "product_variant_proposals": [
                        {
                            "product_id": product_id,
                            "variant_name": "Audit Blue",
                            "target_price": 42,
                            "rationale": "Exercise the materialization path.",
                        },
                        {
                            "product_id": product_id,
                            "variant_name": "Audit Red",
                            "target_price": 42,
                            "rationale": "Exercise the rejection path.",
                        },
                    ]
                }
            ),
        ],
    )
    decision = CEODecision(
        quarterly_goal="Rule on every launch proposal.",
        launch_approvals=["Audit Blue", "Missing Proposal"],
        launch_rejections=["Audit Red"],
        cx_refund_leniency=0.5,
        rationale="Approve Audit Blue, reject Audit Red, and test an unknown name.",
        memo_summary="Audit Blue is approved and Audit Red is rejected.",
    )

    _apply_ceo(conn, sim_date, decision)

    outcomes = conn.execute(
        """
        SELECT document_id, outcome, reason_code,
               json_extract_string(detail, '$.requested_name'),
               json_extract_string(detail, '$.sku')
        FROM workflow.events
        WHERE event_type = 'launch_ruling'
        ORDER BY event_id
        """
    ).fetchall()
    assert outcomes[0][0:4] == (
        f"LAUNCH-RULING-{sim_date:%Y%m%d}-APPROVAL-0001",
        "accepted",
        "queued_for_development",
        "Audit Blue",
    )
    assert outcomes[0][4] is None
    assert outcomes[1] == (
        f"LAUNCH-RULING-{sim_date:%Y%m%d}-APPROVAL-0002",
        "rejected",
        "unknown_launch_proposal",
        "Missing Proposal",
        None,
    )
    assert outcomes[2] == (
        f"LAUNCH-RULING-{sim_date:%Y%m%d}-REJECTION-0001",
        "accepted",
        "launch_rejected",
        "Audit Red",
        None,
    )

    assert conn.execute(
        "SELECT status, planned_completion_date, materialized_sku "
        "FROM ops.product_development_queue "
        "WHERE source_id = ?",
        [f"CATALOG-VARIANT-{sim_date:%Y%m%d}-0001"],
    ).fetchone() == ("queued", None, None)

    run_tick(conn, 1, run_sanity=False, echo_sanity=False)
    completion_day = conn.execute(
        "SELECT planned_completion_date "
        "FROM ops.product_development_queue "
        "WHERE source_id = ?",
        [f"CATALOG-VARIANT-{sim_date:%Y%m%d}-0001"],
    ).fetchone()[0]
    run_tick(
        conn,
        (completion_day - sim_date).days,
        run_sanity=False,
        echo_sanity=False,
    )
    completed = conn.execute(
        "SELECT status, completed_date, materialized_sku "
        "FROM ops.product_development_queue "
        "WHERE source_id = ?",
        [f"CATALOG-VARIANT-{sim_date:%Y%m%d}-0001"],
    ).fetchone()
    assert completed[0:2] == ("completed", completion_day)
    assert completed[2]

    briefing = render_ceo(conn, completion_day + date.resolution)
    assert "## Outcomes from your prior launch rulings" in briefing
    assert (
        f"| LAUNCH-RULING-{sim_date:%Y%m%d}-APPROVAL-0001 | Audit Blue | "
        "accepted / queued_for_development |"
    ) in briefing
    assert (
        f"| LAUNCH-RULING-{sim_date:%Y%m%d}-APPROVAL-0002 | Missing Proposal | "
        "rejected / unknown_launch_proposal |"
    ) in briefing
    assert (
        f"| LAUNCH-RULING-{sim_date:%Y%m%d}-REJECTION-0001 | Audit Red | "
        "accepted / launch_rejected |"
    ) in briefing
    conn.close()


def test_new_platform_launch_approval_routes_to_quote_without_materializing(
    tmp_path,
):
    conn = init_db(tmp_path / "platform-routing.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = opening + date.resolution
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, "
        " rationale, memo_summary) "
        "VALUES ('DEC-PRIOR-PLATFORM', ?, 'product', 'product_plan', ?, '', '')",
        [
            opening,
            json.dumps(
                {
                    "new_products": [
                        {
                            "name": "Bounded Platform",
                            "category": "outdoor",
                            "platform_new": True,
                            "tooling_cost": 50_000,
                            "target_cost": 20,
                            "target_price": 80,
                            "rationale": "Route through supplier quote controls.",
                        }
                    ]
                }
            ),
        ],
    )
    decision = CEODecision(
        quarterly_goal="Use bounded launch authority.",
        launch_approvals=["Bounded Platform"],
        cx_refund_leniency=0.5,
        rationale="Approve the launch proposal for supplier sourcing.",
        memo_summary="Bounded Platform is approved for supplier sourcing.",
    )

    _apply_ceo(conn, sim_date, decision)

    assert conn.execute(
        "SELECT outcome, reason_code, to_status FROM workflow.events "
        "WHERE event_type = 'launch_ruling'"
    ).fetchone() == (
        "accepted",
        "routed_to_capex_workflow",
        "pending_supplier_quote",
    )
    assert conn.execute(
        "SELECT count(*) FROM catalog.products WHERE name = 'Bounded Platform'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM catalog.tooling_assets "
        "WHERE capitalized_date = ?",
        [sim_date],
    ).fetchone()[0] == 0
    conn.close()


def test_policy_levers_resolve_into_engine_parameters(tmp_path):
    conn = init_db(tmp_path / "policy-actions.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES ('DEC-SUPPLY-POLICY', ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [
            sim_date,
            json.dumps({
                "purchase_orders": [],
                "reorder_point_updates": [
                    {"sku": "SKU-0101", "reorder_point_units": 900, "safety_stock_units": 300}
                ],
                "liquidation_proposals": [],
                "cancel_purchase_order_ids": [],
                "expedite_skus": [],
            }),
        ],
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES ('DEC-WAREHOUSE-POLICY', ?, 'warehouse', 'warehouse_plan', ?, '', '')",
        [sim_date, json.dumps({"shifts": 2, "ship_speed_target_days": 1.0})],
    )

    params = resolve_params(conn, sim_date, persist=False)

    # An inventory-policy edit does not prove the planner reviewed every due
    # reorder.  Mechanical replenishment stays on unless that exact-day plan
    # carries a complete replenishment review (or a legacy plan buys stock).
    assert params.supply.auto_replenish_enabled is True
    assert params.supply.reorder_point_units_by_sku["SKU-0101"] == 900
    assert params.supply.safety_stock_units_by_sku["SKU-0101"] == 300
    assert params.warehouse.shifts == 2
    assert params.warehouse.ship_speed_target_days == 1
    conn.close()


def test_ceo_launch_approval_is_consumed_by_supplier_quote_pipeline(tmp_path):
    conn = init_db(tmp_path / "capex-actions.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = date.fromordinal(opening.toordinal() + 1)
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES ('DEC-PRODUCT', ?, 'product', 'product_plan', ?, '', '')",
        [
            date.fromordinal(sim_date.toordinal() - 1),
            json.dumps({"new_products": [{"name": "Shelfline", "platform_new": True}]}),
        ],
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES ('DEC-CEO', ?, 'ceo', 'ceo_decision', ?, '', '')",
        [
            sim_date,
            json.dumps(
                {
                    "launch_approvals": ["Shelfline"],
                    "launch_rejections": [],
                }
            ),
        ],
    )

    approved = negotiation._approved_platforms(conn, sim_date)

    assert [proposal["name"] for proposal in approved] == ["Shelfline"]
    conn.close()
