"""Focused regressions for the PR 8 review findings."""

import json
from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world

from agentic_company.agents.base import AgentRunner, LineStopped
from agentic_company.agents import comms, preflight, weekly_actions
from agentic_company.agents.dashboard_support import latest_decision_payload
from agentic_company.agents.departments import (
    AgentPhaseResult,
    _Draft,
    _latest_payload,
    _record_decision,
    _reset_roles,
    _run_coordinated_preflight,
    _run_role,
)
from agentic_company.agents.forecast_uncertainty import forecast_scenarios
from agentic_company.agents.schemas import (
    AccountCommitment,
    FinancePlan,
    FinancePolicyPlan,
    FinanceRulingPlan,
    PlannedPO,
    RecoveryOTB,
    SalesPlan,
    SupplyPlan,
)
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db


DAY = date(2026, 3, 2)


def _world(tmp_path):
    conn = init_db(tmp_path / "pr8-review-fixes.duckdb")
    seed_fixture_world(conn, DAY)
    return conn


def _text_plan(plan_type, **values):
    return plan_type(rationale="Hold the current plan.", memo_summary="No changes.", **values)


def test_forecast_scenarios_selects_latest_revision(tmp_path):
    conn = _world(tmp_path)
    current = DAY + timedelta(days=35)
    forecast_month = date(2026, 4, 1)
    conn.executemany(
        "INSERT INTO comms.forecasts "
        "(forecast_id, sim_date, forecast_month, sku, channel, forecast_units, "
        "forecast_revenue, author_role, method, confidence) "
        "VALUES (?, ?, ?, ?, NULL, ?, 0, 'product', 'test', 0.5)",
        [
            ("FC-old", DAY, forecast_month, "SKU-0101", 100),
            ("FC-new", current, forecast_month, "SKU-0101", 125),
        ],
    )

    result = forecast_scenarios(conn, current, months=[forecast_month])

    assert result[0]["forecast_units"] == 125
    conn.close()


def test_account_wide_handoff_is_resolved_and_replay_cleanup_is_scoped(
    tmp_path,
):
    conn = _world(tmp_path)
    account_id, sku = conn.execute(
        "SELECT account_id, sku FROM wholesale.placements "
        "WHERE coalesce(status, 'active') = 'active' "
        "ORDER BY placement_id LIMIT 1"
    ).fetchone()
    sales = _text_plan(
        SalesPlan,
        account_commitments=[
            AccountCommitment(
                account_id=account_id,
                sku=None,
                committed_units=100,
            )
        ],
    )

    from agentic_company.agents.sales_actions import apply_sales_commitments

    apply_sales_commitments(conn, DAY, sales)
    handoff_id, subject_id, status = conn.execute(
        "SELECT handoff_id, subject_id, status FROM comms.handoffs "
        "WHERE from_role = 'sales'"
    ).fetchone()
    assert subject_id == f"{account_id}:*"
    assert status == "pending"

    weekly_actions.apply_supply(
        conn,
        Settings(),
        DAY,
        _text_plan(SupplyPlan),
    )
    assert conn.execute(
        "SELECT status, resolving_decision_id FROM comms.handoffs "
        "WHERE handoff_id = ?",
        [handoff_id],
    ).fetchone() == ("countered", f"DEC-{DAY:%Y%m%d}-supply_chain")

    finance_handoff_id = f"HO-{DAY:%Y%m%d}-supply-finance-POR-review"
    comms.create_handoff(
        conn,
        handoff_id=finance_handoff_id,
        sim_date=DAY,
        from_role="supply_chain",
        to_role="finance",
        category="purchase_exception",
        subject_type="purchase_request",
        subject_id="POR-review",
        requested_outcome="rule on the exact purchase exception",
    )
    weekly_actions.apply_finance(
        conn,
        DAY,
        _text_plan(FinancePlan, denied_po_ids=["POR-review"]),
    )
    assert conn.execute(
        "SELECT status FROM comms.handoffs "
        "WHERE subject_id = ?",
        ["POR-review"],
    ).fetchone() == ("rejected",)

    comms.create_handoff(
        conn,
        handoff_id="HO-replay-source",
        sim_date=DAY,
        from_role="sales",
        to_role="supply_chain",
        category="commitment_coverage",
        subject_type="account_commitment",
        subject_id=f"{account_id}:{sku}",
        requested_outcome="confirm feasible supply coverage",
    )
    comms.create_handoff(
        conn,
        handoff_id="HO-replay-inbound",
        sim_date=DAY,
        from_role="product",
        to_role="sales",
        category="launch_readiness",
        subject_type="sku",
        subject_id=sku,
        requested_outcome="confirm launch readiness",
    )
    _reset_roles(conn, DAY, ("sales",))
    assert conn.execute(
        "SELECT count(*) FROM comms.handoffs WHERE handoff_id = 'HO-replay-source'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM comms.handoffs WHERE handoff_id = 'HO-replay-inbound'"
    ).fetchone()[0] == 1
    conn.close()


def test_failed_coordinated_repair_discards_executable_draft(
    tmp_path,
    monkeypatch,
):
    conn = _world(tmp_path)
    settings = Settings()
    settings.agents.on_error = "degrade"
    decision = _text_plan(
        SalesPlan,
        account_commitments=[
            AccountCommitment(
                account_id="ACC-001",
                sku="SKU-0101",
                committed_units=100,
            )
        ],
    )
    _record_decision(
        conn,
        DAY,
        "sales",
        decision,
        "CALL-original",
    )
    material = preflight.PreflightDiagnostic(
        code="forced_conflict",
        role="sales",
        severity="material",
        subject="SKU-0101",
        message="The coordinated plan is invalid.",
    )
    monkeypatch.setattr(
        preflight,
        "preflight_plans",
        lambda *_args, **_kwargs: preflight.PreflightResult(
            DAY,
            "company",
            (material,),
        ),
    )
    monkeypatch.setattr(
        "agentic_company.agents.departments.dashboards.render_briefing",
        lambda *_args, **_kwargs: "briefing",
    )

    class FailedRepairRunner:
        content = ""

        def call_structured_logged(self, *args, **_kwargs):
            self.content = args[3]
            raise RuntimeError("repair failed")

    runner = FailedRepairRunner()
    draft = _Draft("sales", "monthly_sop", SalesPlan, decision)
    result = AgentPhaseResult(DAY, ran=["sales"], failed=[])
    _run_coordinated_preflight(
        conn,
        settings,
        runner,
        DAY,
        [],
        result,
        [draft],
    )

    assert "## Current typed draft" in runner.content
    assert (
        json.dumps(decision.model_dump(mode="json"), default=str)
        in runner.content
    )
    assert draft.decision is None
    assert result.ran == []
    assert result.failed == ["sales"]
    assert conn.execute(
        "SELECT count(*) FROM ground_truth.decisions "
        "WHERE decision_id = 'DEC-20260302-sales'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM comms.memos "
        "WHERE decision_id = 'DEC-20260302-sales'"
    ).fetchone()[0] == 0
    conn.close()


def test_role_preflight_repair_receives_current_typed_draft(
    tmp_path,
    monkeypatch,
):
    conn = _world(tmp_path)
    settings = Settings()
    decision = _text_plan(
        SalesPlan,
        account_commitments=[
            AccountCommitment(
                account_id="ACC-001",
                sku="SKU-0101",
                committed_units=100,
            )
        ],
    )
    material = preflight.PreflightDiagnostic(
        code="forced_conflict",
        role="sales",
        severity="material",
        subject="SKU-0101",
        message="The plan is invalid.",
    )
    checks = iter(
        (
            preflight.PreflightResult(DAY, "sales", (material,)),
            preflight.PreflightResult(DAY, "sales", ()),
        )
    )
    monkeypatch.setattr(
        preflight,
        "preflight_plan",
        lambda *_args, **_kwargs: next(checks),
    )
    monkeypatch.setattr(
        preflight,
        "record_preflight",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "agentic_company.agents.departments.dashboards.render_briefing",
        lambda *_args, **_kwargs: "briefing",
    )

    class RepairRunner:
        contents: list[str] = []

        def call_structured_logged(self, *args, **_kwargs):
            self.contents.append(args[3])
            return decision, f"CALL-{len(self.contents)}"

    runner = RepairRunner()
    result = AgentPhaseResult(DAY, ran=[], failed=[])

    repaired = _run_role(
        conn,
        settings,
        runner,
        "sales",
        "monthly_sop",
        SalesPlan,
        DAY,
        [],
        result,
        preflight_enabled=True,
    )

    assert repaired == decision
    assert len(runner.contents) == 2
    assert "## Current typed draft" in runner.contents[1]
    assert (
        json.dumps(decision.model_dump(mode="json"), default=str)
        in runner.contents[1]
    )
    conn.close()


def test_coordinated_preflight_uses_context_and_assigns_supply_ownership(tmp_path):
    conn = _world(tmp_path)
    account_id, sku, supplier_id = conn.execute(
        "SELECT p.account_id, p.sku, s.primary_supplier_id "
        "FROM wholesale.placements p JOIN catalog.skus s USING (sku) "
        "WHERE coalesce(p.status, 'active') = 'active' "
        "ORDER BY p.placement_id LIMIT 1"
    ).fetchone()
    sales = _text_plan(
        SalesPlan,
        account_commitments=[
            AccountCommitment(
                account_id=account_id,
                sku=sku,
                committed_units=3_000,
            )
        ],
    )
    supply = _text_plan(
        SupplyPlan,
        purchase_orders=[
            PlannedPO(sku=sku, qty=10, supplier_id=supplier_id)
        ],
    )
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [DAY],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET available_units = 0, "
        "on_order_units = 0 WHERE sim_date = ? AND sku = ?",
        [snapshot_date, sku],
    )

    result = preflight.preflight_plans(
        conn,
        Settings(),
        DAY,
        {"supply_chain": supply},
        context_plans={"sales": sales},
    )

    diagnostic = next(
        item
        for item in result.diagnostics
        if item.code == "commitment_exceeds_new_purchase"
    )
    assert diagnostic.role == "supply_chain"
    assert diagnostic.severity == "material"
    conn.close()


def test_current_decision_helpers_do_not_resurrect_prior_period(tmp_path):
    conn = _world(tmp_path)
    old_day = DAY - timedelta(days=28)
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            "DEC-old-sales",
            old_day,
            "sales",
            "sales_plan",
            '{"account_commitments": []}',
            "old rationale",
            "old memo",
        ],
    )

    assert latest_decision_payload(conn, "sales_plan", DAY, exact=True) == {}
    assert latest_decision_payload(conn, "sales_plan", DAY) == {
        "account_commitments": []
    }
    # The legacy CEO applier intentionally retains its prior-period fallback
    # for direct/replay callers; the new dashboard surface uses exact=True.
    assert _latest_payload(conn, "sales_plan", DAY) == {
        "account_commitments": []
    }
    conn.close()


def test_finance_policy_adapter_accepts_observational_term_loan_prose(tmp_path):
    conn = _world(tmp_path)
    plan = FinancePolicyPlan(
        inventory_otb=None,
        recovery_otb=None,
        payables_terms_requests=[],
        capital_raise_request=None,
        loan_request=None,
        cash_notes="Continue preserving liquidity.",
        rationale="I will continue watching the term-loan exposure.",
        memo_summary="No financing action is requested this cadence.",
    )

    weekly_actions.apply_finance_policy(conn, DAY, plan)

    assert conn.execute(
        "SELECT count(*) FROM sim.run_log "
        "WHERE sim_date = ? AND component = 'agents.finance'",
        [DAY],
    ).fetchone()[0] == 0
    conn.close()


def test_finance_policy_adapter_preserves_nested_recovery_otb(tmp_path):
    conn = _world(tmp_path)
    plan = FinancePolicyPlan(
        recovery_otb=RecoveryOTB(
            amount=25_000.0,
            sku_allowlist=["SKU-0101"],
        ),
        rationale="Ring-fence a recovery budget for the named material stockout.",
        memo_summary="The recovery envelope is approved for this cadence.",
    )

    weekly_actions.apply_finance_policy(conn, DAY, plan)

    detail = conn.execute(
        "SELECT detail FROM workflow.events "
        "WHERE event_id = ?",
        [f"EVT-FINANCE-RECOVERY-OTB-{DAY:%Y%m%d}"],
    ).fetchone()[0]
    assert json.loads(detail)["recovery_otb"] == 25_000.0
    conn.close()


def test_finance_policy_reports_a_missing_typed_loan_request_for_commitment():
    plan = FinancePolicyPlan(
        inventory_otb=None,
        loan_request=None,
        rationale="I will request a term-loan from the bank.",
        memo_summary="Opening financing now.",
    )

    [mismatch] = plan.prose_action_mismatches()
    assert mismatch.fields == ("loan_request",)


def test_finance_ruling_reports_financing_prose_it_cannot_execute():
    plan = FinanceRulingPlan(
        rationale="I am escalating the term-loan with the bank.",
        memo_summary="Opening financing now.",
    )

    [mismatch] = plan.prose_action_mismatches()
    assert "FinancePolicyPlan.loan_request" in (mismatch.remediation or "")


def test_finance_ruling_adapter_accepts_observational_financing_prose(tmp_path):
    conn = _world(tmp_path)
    plan = FinanceRulingPlan(
        rationale="I am monitoring the term-loan exposure.",
        memo_summary="No financing action is requested in this ruling pass.",
    )

    weekly_actions.apply_finance_rulings(conn, DAY, plan)

    assert conn.execute(
        "SELECT count(*) FROM sim.run_log "
        "WHERE sim_date = ? AND component = 'agents.finance'",
        [DAY],
    ).fetchone()[0] == 0
    conn.close()


def test_finance_ruling_adapter_does_not_revalidate_an_accepted_phase_plan(
    tmp_path,
):
    conn = _world(tmp_path)
    # This mirrors an object accepted by the old phase schema before the
    # financing-prose guard moved to FinanceRulingPlan.
    accepted_phase_plan = FinanceRulingPlan.model_construct(
        rationale="I am escalating the term-loan with the bank.",
        memo_summary="Historical accepted ruling payload.",
    )

    weekly_actions.apply_finance_rulings(
        conn,
        DAY,
        accepted_phase_plan,
    )

    assert conn.execute(
        "SELECT count(*) FROM sim.run_log "
        "WHERE sim_date = ? AND component = 'agents.finance'",
        [DAY],
    ).fetchone()[0] == 0
    conn.close()


def test_split_finance_applier_failure_is_a_resumable_line_stop(
    tmp_path,
    monkeypatch,
):
    from test_agents import FakeLLM, build_world, full_payloads, settings
    from agentic_company.agents.departments import run_weekly_agents

    conn = build_world(tmp_path, "finance-applier-line-stop.duckdb")

    def fail_ruling(*_args, **_kwargs):
        raise ValueError("deterministic ruling application failed")

    monkeypatch.setattr(
        weekly_actions,
        "apply_finance_rulings",
        fail_ruling,
    )
    with pytest.raises(LineStopped) as raised:
        run_weekly_agents(
            conn,
            settings(),
            DAY,
            runner=AgentRunner(
                settings(),
                backend=FakeLLM(full_payloads()),
            ),
            split_finance=True,
            preflight_enabled=False,
        )

    assert raised.value.purpose == "weekly_finance_rulings_apply"
    assert "The day was rolled back" in str(raised.value)
    assert "re-run `sim tick`" in str(raised.value)
    conn.close()


def test_live_split_weekly_path_runs_coordinated_preflight(tmp_path, monkeypatch):
    from test_agents import FakeLLM, build_world, full_payloads, settings
    from agentic_company.agents.departments import run_weekly_agents

    conn = build_world(tmp_path, "coordinated-weekly.duckdb")
    calls = []
    original = preflight.preflight_plans

    def spy(conn, settings, sim_date, plans, **kwargs):
        calls.append((set(plans), set((kwargs.get("context_plans") or {}))))
        return original(conn, settings, sim_date, plans, **kwargs)

    monkeypatch.setattr(preflight, "preflight_plans", spy)
    result = run_weekly_agents(
        conn,
        settings(),
        DAY,
        runner=AgentRunner(settings(), backend=FakeLLM(full_payloads())),
        split_finance=True,
        preflight_enabled=True,
    )

    assert result.ok
    assert any(
        {"supply_chain", "marketing", "warehouse"}.issubset(plan_roles)
        for plan_roles, _context_roles in calls
    )
    conn.close()
