from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from agentic_company.agents import negotiation, platform_governance, preflight
from agentic_company.agents.ceo_actions import apply_ceo_decision
from agentic_company.agents.dashboard_product import render_product
from agentic_company.agents.department_recording import record_decision
from agentic_company.agents.schemas import CEODecision, ProductPlan, ProductProposal
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db

from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def _decision_context() -> dict[str, str]:
    return {
        "rationale": "Make the platform decision explicit.",
        "memo_summary": "The quarterly platform review is recorded.",
    }


def _platform() -> dict[str, object]:
    return {
        "name": "Ridgeline Cooler",
        "category": "outdoor",
        "tooling_cost": 50_000.0,
        "target_cost": 20.0,
        "target_price": 80.0,
        "rationale": "The assortment has no insulated food platform.",
    }


def test_product_schema_is_canonical_and_legacy_new_products_still_parse():
    schema = ProductPlan.model_json_schema()
    assert "platform_proposals" in schema["properties"]
    assert "platform_review" in schema["properties"]
    assert "new_products" not in schema["properties"]
    assert "platform_new" not in json.dumps(schema)

    canonical = ProductPlan.model_validate(
        {
            **_decision_context(),
            "platform_proposals": [_platform()],
            "platform_review": {
                "decision": "propose",
                "reason": "Open a genuinely new category platform.",
            },
        }
    )
    dumped = canonical.model_dump(mode="json")
    assert [item["name"] for item in dumped["platform_proposals"]] == [
        "Ridgeline Cooler"
    ]
    assert "new_products" not in dumped
    assert "platform_new" not in dumped["platform_proposals"][0]

    legacy = ProductPlan.model_validate(
        {
            **_decision_context(),
            "new_products": [{**_platform(), "platform_new": True}],
        }
    )
    assert legacy.platform_proposals[0].name == "Ridgeline Cooler"
    assert legacy.platform_review is not None
    assert legacy.platform_review.decision == "propose"

    with pytest.raises(ValueError, match="product_variant_proposals"):
        ProductPlan.model_validate(
            {
                **_decision_context(),
                "new_products": [{**_platform(), "platform_new": False}],
            }
        )

    with pytest.raises(ValueError, match="product_variant_proposals"):
        ProductPlan(
            **_decision_context(),
            new_products=[
                ProductProposal(**_platform(), platform_new=False)
            ],
        )

    with pytest.raises(ValueError, match="remove platform_new"):
        ProductPlan.model_validate(
            {
                **_decision_context(),
                "platform_proposals": [
                    {**_platform(), "platform_new": False}
                ],
                "platform_review": {
                    "decision": "propose",
                    "reason": "Ambiguous authoring must be rejected.",
                },
            }
        )

    with pytest.raises(ValueError, match="remove platform_new"):
        ProductPlan(
            **_decision_context(),
            platform_proposals=[
                ProductProposal(**_platform(), platform_new=False)
            ],
            platform_review={
                "decision": "propose",
                "reason": "Ambiguous authoring must be rejected.",
            },
        )


def test_due_platform_review_is_rendered_enforced_and_revisited(tmp_path):
    review_day = date(2026, 4, 6)
    conn = init_db(tmp_path / "platform-review-cadence.duckdb")
    seed_fixture_world(conn, review_day)

    status = platform_governance.review_status(conn, review_day)
    assert (status.due, status.due_reason) == (
        True,
        "quarterly_review_due",
    )
    briefing = render_product(conn, review_day)
    assert "## Quarterly platform review" in briefing
    assert "Due this cadence (quarterly_review_due)" in briefing
    assert "Omitting the review will fail deterministic preflight" in briefing

    omitted = ProductPlan(**_decision_context())
    result = preflight.preflight_plan(
        conn,
        Settings(),
        review_day,
        "product",
        omitted,
    )
    assert [item.code for item in result.material] == [
        "platform_review_required"
    ]

    revisit = review_day + timedelta(days=28)
    deferred = ProductPlan(
        **_decision_context(),
        platform_review={
            "decision": "defer",
            "reason": "The active development queue must clear first.",
            "revisit_date": revisit,
        },
    )
    assert preflight.preflight_plan(
        conn,
        Settings(),
        review_day,
        "product",
        deferred,
    ).ok
    record_decision(conn, review_day, "product", deferred, None)

    assert platform_governance.review_status(
        conn, review_day + timedelta(days=1)
    ).due is False
    revisit_status = platform_governance.review_status(conn, revisit)
    assert (revisit_status.due, revisit_status.due_reason) == (
        True,
        "defer_revisit_due",
    )
    conn.close()


def test_canonical_platform_proposal_keeps_ceo_to_quote_routing(tmp_path):
    conn = init_db(tmp_path / "canonical-platform-routing.duckdb")
    opening = seed_fixture_world(conn, date(2026, 4, 5))
    sim_date = opening + timedelta(days=1)
    plan = ProductPlan(
        **_decision_context(),
        platform_proposals=[_platform()],
        platform_review={
            "decision": "propose",
            "reason": "The quarterly review found a platform-level gap.",
        },
    )
    record_decision(conn, opening, "product", plan, None)
    decision = CEODecision(
        launch_approvals=["Ridgeline Cooler"],
        cx_refund_leniency=0.5,
        rationale="Approve the exact Product platform proposal.",
        memo_summary="Ridgeline Cooler proceeds to supplier quote.",
    )
    record_decision(conn, sim_date, "ceo", decision, None)
    apply_ceo_decision(conn, sim_date, decision)

    assert conn.execute(
        "SELECT outcome, reason_code, to_status FROM workflow.events "
        "WHERE event_type = 'launch_ruling'"
    ).fetchone() == (
        "accepted",
        "routed_to_capex_workflow",
        "pending_supplier_quote",
    )
    approved = negotiation._approved_platforms(conn, sim_date)
    assert [proposal["name"] for proposal in approved] == [
        "Ridgeline Cooler"
    ]
    assert conn.execute(
        "SELECT count(*) FROM catalog.products WHERE name = 'Ridgeline Cooler'"
    ).fetchone() == (0,)
    conn.close()
