"""Concurrency boundaries for independent department draft calls."""

from __future__ import annotations

from datetime import date, timedelta
from threading import Barrier, Lock

import pytest

from agentic_company.agents.base import AgentRunner, LineStopped
from agentic_company.agents.departments import run_monthly_sop, run_weekly_agents
from agentic_company.simulation import run_tick

from test_agents import FakeLLM, build_world, full_payloads, settings


class BarrierLLM(FakeLLM):
    """Hold the independent wave until every expected role has arrived."""

    def __init__(self, payloads, target_schemas: set[str]):
        super().__init__(payloads)
        self.target_schemas = target_schemas
        self.barrier = Barrier(len(target_schemas))
        self._lock = Lock()
        self.active = 0
        self.max_active = 0

    def complete(self, *, model, messages, response_format, max_tokens):
        schema = (response_format or {}).get("json_schema", {}).get("name", "")
        if schema in self.target_schemas:
            with self._lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                self.barrier.wait(timeout=5)
                return super().complete(
                    model=model,
                    messages=messages,
                    response_format=response_format,
                    max_tokens=max_tokens,
                )
            finally:
                with self._lock:
                    self.active -= 1
        return super().complete(
            model=model,
            messages=messages,
            response_format=response_format,
            max_tokens=max_tokens,
        )


def test_monthly_sales_and_product_drafts_overlap(tmp_path):
    conn = build_world(tmp_path, "monthly-parallel.duckdb")
    run_tick(conn, 30, echo_sanity=False)
    sim_date = date(2026, 4, 6)
    test_settings = settings()
    backend = BarrierLLM(full_payloads(), {"SalesPlan", "ProductPlan"})

    result = run_monthly_sop(
        conn,
        test_settings,
        sim_date,
        AgentRunner(test_settings, backend=backend),
        preflight_enabled=True,
    )

    assert result.failed == []
    assert result.ran == ["ceo", "sales", "product"]
    assert backend.max_active >= 2
    assert {
        row[0]
        for row in conn.execute(
            "SELECT agent_role FROM ground_truth.llm_calls "
            "WHERE sim_date = ? AND purpose = 'monthly_sop'",
            [sim_date],
        ).fetchall()
    } >= {"sales", "product", "ceo"}
    conn.close()


def test_weekly_operating_drafts_overlap_after_finance_policy(tmp_path):
    conn = build_world(tmp_path, "weekly-parallel.duckdb")
    run_tick(conn, 14, echo_sanity=False)
    sim_date = date(2026, 3, 16)
    test_settings = settings()
    backend = BarrierLLM(
        full_payloads(),
        {"SupplyPlan", "MarketingPlan", "WarehousePlan"},
    )

    result = run_weekly_agents(
        conn,
        test_settings,
        sim_date,
        AgentRunner(test_settings, backend=backend),
        split_finance=True,
        preflight_enabled=True,
    )

    assert result.failed == []
    assert {
        "supply_chain",
        "marketing",
        "warehouse",
        "finance",
    } <= set(result.ran)
    assert backend.max_active >= 3
    conn.close()


def test_parallel_wave_failure_rolls_back_successful_siblings(tmp_path):
    conn = build_world(tmp_path, "parallel-failure.duckdb")
    run_tick(conn, 14, echo_sanity=False)
    sim_date = date(2026, 3, 16)
    test_settings = settings()
    payloads = full_payloads()
    payloads.pop("MarketingPlan")
    runner = AgentRunner(test_settings, backend=FakeLLM(payloads))

    def weekly(c, d):
        return run_weekly_agents(
            c,
            test_settings,
            d,
            runner,
            split_finance=True,
            preflight_enabled=True,
        )

    with pytest.raises(LineStopped) as raised:
        run_tick(
            conn,
            1,
            on_weekly_agents=weekly,
            echo_sanity=False,
        )

    assert raised.value.role == "marketing"
    assert conn.execute("SELECT sim_date FROM sim.state").fetchone()[0] == sim_date - timedelta(days=1)
    assert conn.execute(
        "SELECT count(*) FROM ground_truth.decisions WHERE sim_date = ?",
        [sim_date],
    ).fetchone()[0] == 0
    durable = conn.execute(
        "SELECT agent_role, count(*) FROM ground_truth.llm_calls "
        "WHERE sim_date = ? GROUP BY agent_role",
        [sim_date],
    ).fetchall()
    assert durable == [("marketing", test_settings.agents.max_attempts)]
    conn.close()
