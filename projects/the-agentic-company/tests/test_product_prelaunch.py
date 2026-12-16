from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world

from agentic_company.agents.dashboard_product import render_product
from agentic_company.agents.departments import _apply_product
from agentic_company.agents.schemas import ProductPlan
from agentic_company.db import init_db


pytestmark = pytest.mark.action_surface_acceptance


DECISION_DATE = date(2026, 5, 4)
LAUNCH_DATE = date(2026, 7, 18)
SKU = "SKU-0303"


def _future_launch(conn) -> None:
    conn.execute(
        "UPDATE catalog.skus "
        "SET launch_date = ?, is_active = true "
        "WHERE sku = ?",
        [LAUNCH_DATE, SKU],
    )


def test_future_launch_is_labeled_scheduled_not_live(tmp_path):
    conn = init_db(tmp_path / "scheduled-launch-briefing.duckdb")
    seed_fixture_world(conn)
    try:
        _future_launch(conn)

        briefing = render_product(conn, DECISION_DATE)
        scheduled = briefing.split(
            "## Scheduled launches (not yet live; build-ahead planning)"
        )[1].split("## Recent launches")[0]
        recent = briefing.split(
            "## Recent launches (live under 6 months)"
        )[1].split("## Discontinuation candidates")[0]

        assert SKU in scheduled
        assert "2026-07-18" in scheduled
        assert SKU not in recent
        assert "not sellable before the exact launch date" in scheduled
        assert (
            "Forecast demand in the launch month or later"
            in " ".join(scheduled.split())
        )
    finally:
        conn.close()


def test_prelaunch_forecast_is_rejected_and_launch_month_build_ahead_is_kept(
    tmp_path,
):
    conn = init_db(tmp_path / "prelaunch-forecast-guard.duckdb")
    seed_fixture_world(conn)
    try:
        _future_launch(conn)
        plan = ProductPlan(
            sku_forecasts=[
                {
                    "sku": SKU,
                    "forecast_month": date(2026, 6, 1),
                    "forecast_units": 1_000,
                    "confidence": 0.8,
                },
                {
                    "sku": SKU,
                    "forecast_month": date(2026, 7, 1),
                    "forecast_units": 2_000,
                    "confidence": 0.7,
                },
            ],
            rationale=(
                "Reject impossible June demand and plan the partial launch "
                "month so Supply can build ahead."
            ),
            memo_summary="Forecast the scheduled launch in July.",
        )

        _apply_product(conn, DECISION_DATE, plan)

        assert conn.execute(
            "SELECT forecast_month, forecast_units "
            "FROM comms.forecasts "
            "WHERE sim_date = ? AND author_role = 'product' AND sku = ?",
            [DECISION_DATE, SKU],
        ).fetchall() == [(date(2026, 7, 1), 2_000)]
        outcome, reason, detail = conn.execute(
            "SELECT outcome, reason_code, detail "
            "FROM workflow.events "
            "WHERE event_type = 'sku_forecast'"
        ).fetchone()
        assert (outcome, reason) == (
            "rejected",
            "forecast_before_launch",
        )
        assert json.loads(detail) == {
            "forecast_month": "2026-06-01",
            "forecast_units": 1_000,
            "launch_date": "2026-07-18",
            "sku": SKU,
        }

        next_briefing = render_product(
            conn, DECISION_DATE + timedelta(days=1)
        )
        assert "## Rejected forecast requests" in next_briefing
        assert "rejected / forecast_before_launch" in next_briefing
        assert "2026-06-01" in next_briefing
        assert "2026-07-18" in next_briefing
        assert "Supply can use that" in next_briefing
    finally:
        conn.close()
