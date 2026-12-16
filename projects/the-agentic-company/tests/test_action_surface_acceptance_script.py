from __future__ import annotations

import json
import re
import runpy
import subprocess
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_agents import FakeLLM, full_payloads, settings
from test_dm import dm_payloads

from fixtures import seed_fixture_world

from agentic_company.action_surface import (
    Attempt,
    ExceptionChain,
    GateResult,
    extract_attempts,
    run_gate,
    write_artifacts,
)
from agentic_company.action_surface_acceptance_replay import (
    _table_fingerprint,
)
from agentic_company.action_surface_acceptance_support import (
    ACCEPTANCE_REASONING,
    _write_post_window_briefing_evidence,
)
from agentic_company.agents import build_all_hooks, dm
from agentic_company.checkpoints import write_checkpoint
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine.sanity import Finding
from agentic_company.engine.replay_state import REPLAY_VERIFICATION_TABLES
from agentic_company.erp import commercial
from agentic_company.erp.audit import record_event
from agentic_company.erp.procure_to_pay import StructuralViolation
from agentic_company.simulation import ENGINE_OUTPUT_TABLES, run_tick


SCRIPT = runpy.run_path(
    str(
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "run_action_surface_acceptance.py"
    )
)

pytestmark = pytest.mark.action_surface_acceptance


@pytest.mark.action_surface_acceptance
def test_canned_account_win_reaches_acceptance_ledger_and_report(tmp_path):
    db_path = tmp_path / "canned-account-win.duckdb"
    conn = init_db(db_path)
    offer_date = date(2026, 4, 27)
    sim_date = date(2026, 5, 4)
    seed_fixture_world(conn, offer_date)
    prospect_id = f"PRO-{offer_date:%Y%m%d}-00"
    pitch_terms = {
        "skus": ["SKU-0101"],
        "doors_awarded": 80,
        "sku_door_awards": [{"sku": "SKU-0101", "doors": 80}],
        "price_concession_pct": 0.05,
        "sku_price_concessions": [],
        "payment_terms_days": 60,
        "fill_rate_requirement": 0.95,
        "chargeback_rate": 0.02,
        "term_months": 6,
    }
    payloads = {**full_payloads(), **dm_payloads()}
    base_supply_plan = payloads["SupplyPlan"]

    def account_opportunity_turn(briefing: str) -> dict:
        if f"world turn, {offer_date}" not in briefing:
            return {
                "events": [],
                "market_commentary": "Holding after the prior opportunity.",
            }
        return {
            "events": [
                {
                    "event_type": "account_opportunity",
                    "start_date": offer_date.isoformat(),
                    "duration_days": 63,
                    "narrative": (
                        "A specialty buyer requests a measured pilot."
                    ),
                    "observable_trace": (
                        "An inbound buyer request entered the CRM."
                    ),
                    "prospect_name": "Atlas Specialty",
                    "account_type": "specialty",
                    "doors_hint": 125,
                    "buyer_intent": "Seeking a measured bottle pilot.",
                }
            ],
            "market_commentary": (
                "A bounded specialty opportunity is available."
            ),
        }

    def supply_plan_with_visible_dispositions(briefing: str) -> dict:
        assert callable(base_supply_plan)
        payload = base_supply_plan(briefing)
        dead_skus = re.findall(
            r"(?im)^\|\s*(SKU-\d+)\s*\|[^\n]*\|\s*dead stock\s*\|$",
            briefing,
        )
        single_sourced_skus = re.findall(
            r"(?im)^\|\s*(SKU-\d+)\s*\|[^\n]*\|\s*SINGLE SOURCED\s*\|$",
            briefing,
        )
        payload["exception_dispositions"] = [
            {
                "category": "dead_inventory",
                "subject": sku,
                "disposition": "accepted_failure",
                "explanation": (
                    "Retain this inventory through the new-account pilot and "
                    "do not add another replenishment commitment this cadence."
                ),
            }
            for sku in dead_skus
        ] + [
            {
                "category": "single_sourced_sku",
                "subject": sku,
                "disposition": "accepted_failure",
                "explanation": (
                    "Accept single-source exposure during this bounded "
                    "eight-day pilot rather than start qualification "
                    "without a vetted candidate."
                ),
            }
            for sku in single_sourced_skus
        ]
        return payload

    payloads.update(
        {
            "DMWeeklyTurn": account_opportunity_turn,
            "SupplyPlan": supply_plan_with_visible_dispositions,
            "MarketBrief": {
                "state_of_the_market": (
                    "A specialty pilot is available for a measured launch."
                ),
                "active_arcs": ["new-account pitch"],
                "intended_pressure": "Make Sales earn bounded distribution.",
            },
            "SalesPlan": {
                "account_commitments": [
                    {
                        "account_id": "ACC-001",
                        "sku": "SKU-0101",
                        "committed_units": 1_800,
                    }
                ],
                "account_pursuits": [
                    {
                        "prospect_id": prospect_id,
                        "starter_skus": ["SKU-0101"],
                        "doors_asked": 100,
                    }
                ],
                "channel_forecasts": [],
                "at_risk_accounts": [],
                "rationale": "Pursue the bounded specialty pilot.",
                "memo_summary": (
                    "Pursuing the new account through the typed pilot."
                ),
            },
            "AccountPitchCompanyOpening": {
                "terms": pitch_terms,
                "private_notes": "The pilot is bounded.",
            },
            "AccountPitchDMCounter": {
                "terms": pitch_terms,
                "private_reasoning": "The buyer accepts the measured pilot.",
                "reservation": "No more than 80 doors.",
                "reservation_price": 1.0,
            },
            "AccountPitchCompanyResponse": {
                "accept": True,
                "counter_terms": None,
                "private_notes": "The bounded terms are executable.",
            },
            "AccountPitchRuling": {
                "decision": "hold_buyer_terms",
                "private_reasoning": "Award the measured pilot.",
            },
        }
    )
    backend = FakeLLM(payloads)
    test_settings = settings()
    hooks = build_all_hooks(test_settings, backend=backend)

    result = run_tick(
        conn,
        8,
        on_weekly_agents=hooks.weekly,
        on_monthly_sop=hooks.monthly,
        on_quarterly=hooks.quarterly,
        on_after_day=hooks.after_day,
        run_sanity=False,
        echo_sanity=False,
    )
    assert (result.start_date, result.end_date) == (offer_date, sim_date)

    required_pitch_schemas = {
        "AccountPitchCompanyOpening",
        "AccountPitchDMCounter",
        "AccountPitchCompanyResponse",
        "AccountPitchRuling",
    }
    assert required_pitch_schemas <= {
        schema_name for schema_name, _content in backend.calls
    }
    assert conn.execute(
        """
        SELECT d.llm_call_id IS NOT NULL, c.error, c.response_json IS NOT NULL
        FROM ground_truth.decisions d
        JOIN ground_truth.llm_calls c USING (llm_call_id)
        WHERE d.decision_id = ?
          AND c.sim_date = d.sim_date
          AND c.agent_role = d.agent_role
        """,
        [f"DEC-{sim_date:%Y%m%d}-sales"],
    ).fetchone() == (True, None, True)
    assert conn.execute(
        """
        SELECT e.llm_call_id IS NOT NULL, c.error, c.response_json IS NOT NULL
        FROM ground_truth.dm_events e
        JOIN ground_truth.llm_calls c USING (llm_call_id)
        WHERE e.event_id = ?
          AND c.sim_date = e.sim_date
          AND c.agent_role = 'dm'
        """,
        [f"DME-{offer_date:%Y%m%d}-00"],
    ).fetchone() == (True, None, True)

    evidence = _write_post_window_briefing_evidence(
        conn,
        tmp_path / "post-window-briefing-evidence.json",
        end_date=sim_date,
        settings=Settings(),
    )
    gate = run_gate(
        conn,
        offer_date,
        sim_date,
        post_window_briefings=evidence,
    )
    ledger_path, report_path = write_artifacts(
        gate,
        tmp_path,
    )

    acquisition = [
        attempt
        for attempt in gate.attempts
        if attempt.kind == "account_acquisition"
    ]
    assert gate.phase_findings == []
    assert gate.ok, gate.failures
    assert gate.cadence_counts == {
        "weekly_expected": 2,
        "weekly_executed": 2,
        "dm_weekly_expected": 2,
        "dm_weekly_executed": 2,
        "monthly_expected": 1,
        "monthly_executed": 1,
        "dm_monthly_expected": 1,
        "dm_monthly_executed": 1,
        "quarterly_expected": 0,
        "quarterly_executed": 0,
    }
    assert len(acquisition) == 1
    assert (
        acquisition[0].outcome,
        acquisition[0].outcome_reason,
        acquisition[0].feedback_visible,
    ) == ("accepted", "applied", True)
    assert conn.execute(
        """
        SELECT status, resulting_account_id
        FROM wholesale.account_prospects WHERE prospect_id = ?
        """,
        [prospect_id],
    ).fetchone() == ("won", "ACC-003")

    ledger = json.loads(ledger_path.read_text())
    account_attempt = next(
        attempt
        for attempt in ledger["attempts"]
        if attempt["kind"] == "account_acquisition"
    )
    assert account_attempt["subjects"] == [prospect_id]
    assert account_attempt["outcome"] == "accepted"
    assert account_attempt["outcome_reason"] == "applied"
    assert account_attempt["feedback_visible"] is True
    report = report_path.read_text()
    assert "- Gate: **PASS**" in report
    assert "## Failures\n\n- None." in report
    assert "`sales.account_pursuits` [account_acquisition]" in report
    assert "outcome=accepted / applied" in report
    assert "next-briefing feedback=True" in report
    assert '"active_accounts": 3' in report
    assert "90-day post-win cooldown" not in dm.DM_PERSONA
    assert "Sales-capacity-dependent post-win" in dm.DM_PERSONA
    conn.close()


def test_post_window_briefings_prove_feedback_without_advancing_state(tmp_path):
    db_path = tmp_path / "post-window.duckdb"
    conn = init_db(db_path)
    end_date = seed_fixture_world(conn, date(2026, 5, 6))
    output = tmp_path / "post-window-briefing-evidence.json"
    state_before = conn.execute("SELECT * FROM sim.state").fetchall()
    counts_before = {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in (
            "ground_truth.decisions",
            "ground_truth.llm_calls",
            "workflow.events",
        )
    }

    records = _write_post_window_briefing_evidence(
        conn,
        output,
        end_date=end_date,
        settings=Settings(),
    )

    assert conn.execute("SELECT * FROM sim.state").fetchall() == state_before
    assert {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in counts_before
    } == counts_before
    assert {
        (item["role"], item["briefing_date"]) for item in records
    } == {
        ("supply_chain", date(2026, 5, 11)),
        ("marketing", date(2026, 5, 11)),
        ("warehouse", date(2026, 5, 11)),
        ("finance", date(2026, 5, 11)),
        ("ceo", date(2026, 6, 1)),
        ("sales", date(2026, 6, 1)),
        ("product", date(2026, 6, 1)),
    }
    artifact = json.loads(output.read_text())
    assert artifact["state_unchanged"] is True
    assert artifact["counts_before"] == artifact["counts_after"]
    assert all(item["briefing_text"] for item in artifact["briefings"])
    assert all(len(item["sha256"]) == 64 for item in artifact["briefings"])
    conn.close()


def test_generated_post_window_marketing_briefing_proves_real_campaign_outcome(
    tmp_path,
):
    conn = init_db(tmp_path / "post-window-marketing.duckdb")
    end_date = seed_fixture_world(conn, date(2026, 5, 6))
    cadence = date(2026, 5, 4)
    decision_id = "DEC-20260504-marketing"
    campaign_id = "CMP-20260504-00"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'marketing', 'marketing_plan', ?, '', '')
        """,
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "promos": [
                        {
                            "sku_scope": ["SKU-0101"],
                            "discount_pct": 0.25,
                            "start_date": cadence.isoformat(),
                            "end_date": date(2026, 5, 31).isoformat(),
                            "promo_code": "RECOVER-DEAD-STOCK",
                        }
                    ]
                }
            ),
        ],
    )
    result = commercial.create_campaign(
        conn,
        commercial.CreateCampaign(
            command_id="MARKETING-CAMPAIGN-20260504-0000",
            campaign_id=campaign_id,
            sim_date=cadence,
            decision_id=decision_id,
            actor_id="marketing",
            name="RECOVER-DEAD-STOCK",
            channel="dtc",
            start_date=cadence,
            end_date=date(2026, 5, 31),
            sku_scope=("SKU-0101",),
            discount_pct=0.25,
        ),
    )
    assert result.outcome == "accepted"

    evidence = _write_post_window_briefing_evidence(
        conn,
        tmp_path / "post-window-briefing-evidence.json",
        end_date=end_date,
        settings=Settings(),
    )
    attempt = next(
        item
        for item in extract_attempts(
            conn,
            cadence,
            cadence,
            post_window_briefings=evidence,
        )
        if item.kind == "promotion"
    )

    assert attempt.outcome_document_id == campaign_id
    assert attempt.outcome == "accepted"
    assert attempt.outcome_reason == "applied"
    assert attempt.next_briefing_date == date(2026, 5, 11)
    assert attempt.feedback_visible is True
    marketing = next(item for item in evidence if item["role"] == "marketing")
    assert (
        f"| 2026-05-04 | {campaign_id} | accepted / applied | active |"
        in marketing["briefing_text"]
    )
    conn.close()


def test_fresh_reset_removes_only_prior_acceptance_outputs(tmp_path):
    for name in SCRIPT["DURABLE_ARTIFACT_NAMES"]:
        (tmp_path / name).write_text("stale", encoding="utf-8")
    database = tmp_path / "company.duckdb"
    database.write_text("managed separately", encoding="utf-8")
    unrelated = tmp_path / "keep-me.txt"
    unrelated.write_text("intentional", encoding="utf-8")

    SCRIPT["_reset_fresh_artifacts"](tmp_path)

    assert all(
        not (tmp_path / name).exists()
        for name in SCRIPT["DURABLE_ARTIFACT_NAMES"]
    )
    assert database.read_text(encoding="utf-8") == "managed separately"
    assert unrelated.read_text(encoding="utf-8") == "intentional"


def test_fresh_main_prunes_an_existing_checkpoint_tree(tmp_path, monkeypatch):
    profile = tmp_path / "saved-profile.json"
    profile.write_text("{}\n", encoding="utf-8")
    database = tmp_path / "company.duckdb"
    database.write_bytes(b"stale isolated database")
    checkpoint = tmp_path / "checkpoints" / "old-run" / "day.duckdb"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_bytes(b"stale checkpoint")
    args = SimpleNamespace(
        config=tmp_path / "config.toml",
        profile_file=profile,
        start_date=date(2026, 4, 1),
        days=35,
        history_days=540,
        model="openai/gpt-5.6-luna",
        artifact_dir=tmp_path,
        db=database,
        fresh=True,
        resume=False,
        provider_retries=3,
    )

    class SettingsReached(RuntimeError):
        pass

    main_globals = SCRIPT["main"].__globals__
    monkeypatch.setitem(main_globals, "_args", lambda: args)
    monkeypatch.setitem(
        main_globals,
        "load_settings",
        lambda _path: (_ for _ in ()).throw(SettingsReached()),
    )

    with pytest.raises(SettingsReached):
        SCRIPT["main"]()

    assert not database.exists()
    assert not (tmp_path / "checkpoints").exists()


def test_acceptance_window_requires_full_decision_calendar_coverage():
    assert SCRIPT["_acceptance_window_failures"](
        date(2026, 4, 1),
        35,
    ) == []

    short = SCRIPT["_acceptance_window_failures"](date(2026, 4, 1), 34)
    assert any("exactly 35 days" in failure for failure in short)

    shifted = SCRIPT["_acceptance_window_failures"](date(2026, 4, 7), 35)
    assert any("two monthly S&OP cycles" in failure for failure in shifted)
    assert any("one quarter start" in failure for failure in shifted)


def test_incomplete_invocation_removes_pass_outputs_but_preserves_continuity(
    tmp_path,
):
    for name in SCRIPT["DURABLE_ARTIFACT_NAMES"]:
        (tmp_path / name).write_text("prior-pass", encoding="utf-8")

    SCRIPT["_invalidate_incomplete_outputs"](tmp_path)

    assert all(
        not (tmp_path / name).exists()
        for name in SCRIPT["COMPLETION_ARTIFACT_NAMES"]
    )
    continuity = set(SCRIPT["DURABLE_ARTIFACT_NAMES"]) - set(
        SCRIPT["COMPLETION_ARTIFACT_NAMES"]
    )
    assert all((tmp_path / name).exists() for name in continuity)


def test_halted_finalization_preserves_failed_erp_audit_only(tmp_path):
    report = tmp_path / "action-surface-report.md"
    report.write_text("PASS\n", encoding="utf-8")
    audit = tmp_path / "erp-integrity-audit.json"
    audit.write_text('{"status":"failed"}\n', encoding="utf-8")

    SCRIPT["_invalidate_incomplete_outputs"](
        tmp_path,
        preserve_failed_erp_audit=True,
    )

    assert not report.exists()
    assert json.loads(audit.read_text())["status"] == "failed"

    audit.write_text('{"status":"passed"}\n', encoding="utf-8")
    SCRIPT["_invalidate_incomplete_outputs"](
        tmp_path,
        preserve_failed_erp_audit=True,
    )
    assert not audit.exists()


def test_isolated_database_guard_rejects_hardlink_to_primary(tmp_path):
    primary = tmp_path / "company.duckdb"
    primary.write_bytes(b"production")
    alias = tmp_path / "smoke.duckdb"
    alias.hardlink_to(primary)
    other = tmp_path / "isolated.duckdb"

    guard = SCRIPT["_validate_isolated_database"]
    script_globals = guard.__globals__
    original_primary = script_globals["PRIMARY_DB"]
    script_globals["PRIMARY_DB"] = primary
    try:
        with pytest.raises(SystemExit, match="refusing to use"):
            guard(primary)
        with pytest.raises(SystemExit, match="refusing to use"):
            guard(alias)
        guard(other)
    finally:
        script_globals["PRIMARY_DB"] = original_primary


def test_primary_database_guard_is_independent_of_working_directory(tmp_path):
    repository_root = Path(__file__).resolve().parents[1]
    primary = repository_root / "data" / "company.duckdb"
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "from pathlib import Path\n"
                "from agentic_company.action_surface_acceptance_support "
                "import _validate_isolated_database\n"
                "_validate_isolated_database(Path(sys.argv[1]))\n"
            ),
            str(primary),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert probe.returncode != 0
    assert "refusing to use data/company.duckdb for acceptance" in probe.stderr


def test_resume_state_must_remain_inside_declared_acceptance_window():
    start = date(2026, 4, 1)
    end = date(2026, 5, 5)
    validate = SCRIPT["_validate_resume_state_date"]

    validate(start - date.resolution, start, end)
    validate(start, start, end)
    validate(end, start, end)
    with pytest.raises(SystemExit, match="outside the acceptance window"):
        validate(start - 2 * date.resolution, start, end)
    with pytest.raises(SystemExit, match="outside the acceptance window"):
        validate(end + date.resolution, start, end)


def test_completed_acceptance_bundle_covers_the_full_artifact_contract(tmp_path):
    db_path = tmp_path / "company.duckdb"
    conn = init_db(db_path)
    opening = seed_fixture_world(conn, date(2026, 4, 1))
    adaptation = Attempt(
        attempt_id="ATT-ADAPT",
        sim_date=opening,
        role="supply_chain",
        field="exception_dispositions",
        kind="explicit_adaptation",
        subjects=["SKU-0101"],
        decision_id="DEC-ADAPT",
        summary="reduce the next buy and monitor sell-through",
        outcome="accepted",
        outcome_reason="adapted",
        outcome_ref="EVT-ADAPT",
        outcome_event_type="business_exception_disposition",
        outcome_document_id="dead_inventory:SKU-0101",
        next_briefing_date=opening,
        feedback_visible=True,
    )
    terminal = Attempt(
        attempt_id="ATT-TERMINAL",
        sim_date=opening,
        role="ceo",
        field="launch_rejections",
        kind="launch_rejection",
        subjects=["Emerald"],
        decision_id="DEC-TERMINAL",
        summary="reject the launch",
        outcome="accepted",
        outcome_reason="launch_rejected",
        outcome_ref="EVT-LAUNCH-RULING",
        outcome_event_type="launch_ruling",
        outcome_document_id="LAUNCH-RULING-20260401-REJECTION-0001",
        feedback_visible=None,
    )
    final_state = {
        "sim_date": opening,
        "closing_cash": 1_000_000,
        "ap": {"open_amount": 100_000, "overdue_amount": 25_000},
        "debt_and_covenants": {"outstanding_balance": 500_000},
        "wholesale": {"chargebacks_35d": 1},
        "product_lifecycle": {"discontinued_skus_35d": 1},
        "receiving": {"arrived_undischarged_containers": 0},
        "warehouse_capacity": {"utilization_pct": 0.75},
    }
    model_stats = {
        "calls": 2,
        "validation_or_provider_retries": 1,
        "input_tokens": 100,
        "output_tokens": 50,
        "latency_ms": 200,
        "by_role": [
            {
                "role": "ceo",
                "model": "openai/gpt-5.6-luna",
                "reasoning_effort": "high",
                "calls": 2,
                "failed_round_trips": 1,
            }
        ],
    }
    result = GateResult(
        start_date=opening,
        end_date=opening,
        cadence_counts={
            "weekly_expected": 1,
            "weekly_executed": 1,
            "monthly_expected": 1,
            "monthly_executed": 1,
            "quarterly_expected": 1,
            "quarterly_executed": 1,
        },
        chains=[
            ExceptionChain(
                exception_id="dead_inventory:SKU-0101",
                category="dead_inventory",
                owner_role="supply_chain",
                cadence="weekly",
                subject="SKU-0101",
                first_observed=opening,
                last_observed=opening,
                observations=[{"sim_date": opening}],
                attempts=[asdict(adaptation)],
            ),
            ExceptionChain(
                exception_id="launch_governance:Emerald",
                category="launch_governance",
                owner_role="ceo",
                cadence="monthly",
                subject="Emerald",
                first_observed=opening,
                last_observed=opening,
                observations=[{"sim_date": opening}],
                attempts=[asdict(terminal)],
                resolved=True,
                terminal_outcome="accepted:launch_rejected",
            ),
        ],
        attempts=[adaptation, terminal],
        memo_mismatches=[],
        phase_findings=[],
        integrity_findings=[],
        model_stats=model_stats,
        final_state=final_state,
    )
    ledger_path, report_path = write_artifacts(result, tmp_path)

    (tmp_path / "full.log").write_text("complete run\n", encoding="utf-8")
    (tmp_path / "genesis-sanity-findings.json").write_text(
        "[]\n", encoding="utf-8"
    )
    (tmp_path / "sanity-findings.json").write_text(
        '{"genesis":[],"acceptance_window":[]}\n', encoding="utf-8"
    )
    (tmp_path / "run-log.jsonl").write_text("", encoding="utf-8")
    internal_retries = [{"classification": "typed_validation"}]
    (tmp_path / "model-round-trip-retries.json").write_text(
        json.dumps(internal_retries) + "\n", encoding="utf-8"
    )
    (tmp_path / "post-window-briefing-evidence.json").write_text(
        '{"version":1,"briefings":[]}\n', encoding="utf-8"
    )
    retries = [{"retried": True}]
    runtime_segments = [{"status": "passed", "runtime_seconds": 12.5}]
    SCRIPT["_write_run_ledger"](
        tmp_path / "model-retries.json",
        retries=retries,
        runtime_seconds=12.5,
        runtime_segments=runtime_segments,
    )
    erp_path = tmp_path / "erp-integrity-audit.json"
    erp_audit = SCRIPT["_run_main_erp_audit"](
        conn,
        erp_path,
        db_path=db_path,
        through_date=opening,
    )
    determinism = {
        "checkpoints": [{"sim_date": opening}],
        "expected_checkpoint_dates": [opening],
        "runtime_replay": {"status": "passed", "replayed_date": opening},
    }
    (tmp_path / "deterministic-replay-evidence.json").write_text(
        json.dumps(determinism, default=str) + "\n", encoding="utf-8"
    )
    manifest = {
        "status": "passed",
        "mixed_code_or_config": False,
        "inputs": {
            "model": "openai/gpt-5.6-luna",
            "reasoning": "high",
        },
    }
    (tmp_path / "acceptance-manifest.json").write_text(
        json.dumps(manifest) + "\n", encoding="utf-8"
    )
    SCRIPT["_append_completion_report"](
        report_path,
        runtime_total=12.5,
        runtime_segments=runtime_segments,
        retries=retries,
        internal_retries=internal_retries,
        genesis_live_from=opening,
        erp_audit=erp_audit,
        erp_audit_path=erp_path,
        sanity_path=tmp_path / "sanity-findings.json",
        determinism=determinism,
        manifest=manifest,
        genesis_sanity=[],
        exception_chains=result.chains,
    )
    conn.close()

    assert db_path.exists()
    assert all(
        (tmp_path / name).exists()
        for name in SCRIPT["DURABLE_ARTIFACT_NAMES"]
    )
    ledger = json.loads(ledger_path.read_text())
    assert ledger["cadence_counts"]["quarterly_executed"] == 1
    assert ledger["model_stats"]["by_role"][0] == model_stats["by_role"][0]
    assert ledger["final_state"]["ap"]["overdue_amount"] == 25_000
    assert ledger["attempts"][0]["kind"] == "explicit_adaptation"
    assert ledger["attempts"][0]["outcome_ref"] == "EVT-ADAPT"
    persisted_erp_audit = json.loads(erp_path.read_text())
    assert persisted_erp_audit["status"] == "passed"
    assert [item["check"] for item in persisted_erp_audit["checks"]] == [
        "procure_to_pay_integrity.assert_consistent",
        "order_to_cash_integrity.assert_consistent",
        "financing.assert_consistent",
        "supplier_quote_integrity.assert_consistent",
        "catalog.assert_consistent",
        "headcount.assert_consistent",
    ]

    report = report_path.read_text()
    for expected in (
        "openai/gpt-5.6-luna",
        "| ceo |",
        "high",
        "[explicit_adaptation]",
        "reduce the next buy",
        "outcome_ref=`EVT-ADAPT`",
        "Terminal outcome: `accepted:launch_rejected`",
        '"ap":',
        "Runtime: 12.5",
        "model-round-trip-retries.json",
        "erp-integrity-audit.json",
        "supplier-quote lifecycle integrity audits",
        "bounded persisted-state ERP replay passed",
        "## Unresolved terminal business outcomes",
        "`dead_inventory:SKU-0101`",
        "active at the acceptance boundary",
    ):
        assert expected in report


def test_run_ledger_accumulates_resumed_runtime_without_stale_retries(tmp_path):
    path = tmp_path / "model-retries.json"
    path.write_text(
        json.dumps(
            {
                "runtime_seconds": 999,
                "retries": [{"sim_date": "old-diagnostic"}],
            }
        ),
        encoding="utf-8",
    )
    SCRIPT["_reset_fresh_artifacts"](tmp_path)
    SCRIPT["_write_run_ledger"](
        path,
        retries=[],
        runtime_seconds=0,
        runtime_segments=[],
    )

    retries, prior_runtime, segments = SCRIPT["_load_run_ledger"](path)
    assert retries == []
    assert prior_runtime == 0
    assert segments == []

    total = SCRIPT["_record_runtime_segment"](
        path,
        retries=retries,
        prior_runtime_seconds=prior_runtime,
        runtime_segments=segments,
        elapsed_seconds=12.5,
        started_at="2026-07-29T00:00:00-07:00",
        mode="fresh",
        status="interrupted",
        error="KeyboardInterrupt",
    )
    retries, prior_runtime, segments = SCRIPT["_load_run_ledger"](path)
    assert total == 12.5
    assert prior_runtime == 12.5
    assert segments[0]["status"] == "interrupted"

    total = SCRIPT["_record_runtime_segment"](
        path,
        retries=retries,
        prior_runtime_seconds=prior_runtime,
        runtime_segments=segments,
        elapsed_seconds=7.25,
        started_at="2026-07-29T00:01:00-07:00",
        mode="resume",
        status="passed",
    )
    retries, prior_runtime, segments = SCRIPT["_load_run_ledger"](path)
    assert total == 19.75
    assert prior_runtime == 19.75
    assert retries == []
    assert [segment["status"] for segment in segments] == [
        "interrupted",
        "passed",
    ]


def test_late_finalization_error_replaces_premature_runtime_pass(tmp_path):
    path = tmp_path / "model-retries.json"
    segments: list[dict] = []
    SCRIPT["_record_runtime_segment"](
        path,
        retries=[],
        prior_runtime_seconds=10,
        runtime_segments=segments,
        elapsed_seconds=5,
        started_at="2026-07-29T00:01:00-07:00",
        mode="resume",
        status="passed",
    )

    SCRIPT["_mark_runtime_segment_halted"](
        path,
        retries=[],
        prior_runtime_seconds=10,
        runtime_segments=segments,
        elapsed_seconds=6,
        status="halted",
        error="report finalization failed",
    )

    retries, runtime, persisted = SCRIPT["_load_run_ledger"](path)
    assert retries == []
    assert runtime == 16
    assert len(persisted) == 1
    assert persisted[0]["status"] == "halted"
    assert persisted[0]["error"] == "report finalization failed"


def test_manifest_rejects_critical_resume_drift_but_records_code_config_segments(
    tmp_path,
):
    profile = tmp_path / "profile.json"
    profile.write_text('{"saved": true}\n', encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text("[agents]\nenabled = true\n", encoding="utf-8")
    db = tmp_path / "company.duckdb"
    manifest_path = tmp_path / "acceptance-manifest.json"
    args = SimpleNamespace(
        start_date=date(2026, 4, 1),
        days=35,
        history_days=540,
        model="openai/gpt-5.6-luna",
        profile_file=profile,
        config=config,
    )

    manifest = SCRIPT["_prepare_manifest"](
        manifest_path, args, db, mode="fresh"
    )
    assert manifest["mixed_code_or_config"] is False

    # Early diagnostic manifests stored the acceptance-wide all-high policy as
    # one scalar. Resuming one would silently change six roles to low reasoning,
    # so the critical-input drift guard must reject it.
    legacy = json.loads(manifest_path.read_text())
    legacy["inputs"]["reasoning"] = "high"
    manifest_path.write_text(json.dumps(legacy), encoding="utf-8")
    with pytest.raises(SystemExit, match="resume input mismatch for reasoning"):
        SCRIPT["_prepare_manifest"](
            manifest_path, args, db, mode="resume"
        )

    # Code/config drift is recorded as a new segment when critical runtime
    # inputs still match.
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    config.write_text("[agents]\nenabled = true\nmax_attempts = 4\n", encoding="utf-8")
    resumed = SCRIPT["_prepare_manifest"](
        manifest_path, args, db, mode="resume"
    )
    assert resumed["mixed_code_or_config"] is True
    assert resumed["inputs"]["reasoning"] == ACCEPTANCE_REASONING
    assert len(resumed["segments"]) == 2

    changed_model = SimpleNamespace(**{**vars(args), "model": "other/model"})
    with pytest.raises(SystemExit, match="resume input mismatch for model"):
        SCRIPT["_prepare_manifest"](
            manifest_path, changed_model, db, mode="resume"
        )


def test_internal_round_trip_failures_are_exported_with_classification(tmp_path):
    conn = init_db(tmp_path / "internal-retries.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    conn.execute(
        """
        INSERT INTO ground_truth.llm_calls
        (llm_call_id, sim_date, agent_role, model, purpose, request_json,
         response_json, finish_reason, input_tokens, output_tokens, latency_ms,
         error, created_at)
        VALUES ('CALL-INVALID', ?, 'finance', 'test', 'weekly',
                '{"attempt":2}', '{}', 'stop', 100, 50, 123,
                '1 validation error(s): inventory_otb invalid',
                current_timestamp)
        """,
        [opening],
    )
    output = tmp_path / "model-round-trip-retries.json"

    retries = SCRIPT["_export_internal_model_retries"](
        conn, output, opening, opening
    )

    assert retries[0]["attempt"] == 2
    assert retries[0]["classification"] == "typed_validation"
    assert json.loads(output.read_text())[0]["llm_call_id"] == "CALL-INVALID"
    conn.close()


def test_supplier_quote_audit_failure_is_persisted_and_halts_finalization(
    tmp_path,
    monkeypatch,
):
    db_path = tmp_path / "supplier-integrity-failure.duckdb"
    conn = init_db(db_path)
    opening = seed_fixture_world(conn, date(2026, 4, 1))
    output = tmp_path / "erp-integrity-audit.json"

    def fail_supplier_quote_integrity(_conn):
        raise StructuralViolation("orphaned supplier quote lifecycle")

    monkeypatch.setattr(
        SCRIPT["supplier_quote_integrity"],
        "assert_consistent",
        fail_supplier_quote_integrity,
    )
    with pytest.raises(
        StructuralViolation,
        match="orphaned supplier quote lifecycle",
    ):
        SCRIPT["_run_main_erp_audit"](
            conn,
            output,
            db_path=db_path,
            through_date=opening,
        )

    audit = json.loads(output.read_text())
    assert audit["status"] == "failed"
    assert [item["status"] for item in audit["checks"]] == [
        "passed",
        "passed",
        "passed",
        "failed",
    ]
    assert audit["checks"][-1]["check"] == (
        "supplier_quote_integrity.assert_consistent"
    )
    assert "orphaned supplier quote lifecycle" in audit["checks"][-1]["error"]
    conn.close()


def test_runtime_model_policy_requires_luna_with_high_only_for_ceo_and_dm(
    tmp_path,
):
    conn = init_db(tmp_path / "runtime-model-policy.duckdb")
    sim_date = date(2026, 4, 6)
    expected_model = "openai/gpt-5.6-luna"

    calls = [
        ("CALL-CEO", "ceo", expected_model, "high"),
        ("CALL-WAREHOUSE", "warehouse", expected_model, "high"),
        ("CALL-DM", "dm", expected_model, "low"),
    ]
    for call_id, role, model, reasoning in calls:
        conn.execute(
            """
            INSERT INTO ground_truth.llm_calls
            (llm_call_id, sim_date, agent_role, model, purpose, request_json,
             error, created_at)
            VALUES (?, ?, ?, ?, 'acceptance-policy-test', ?, NULL,
                    current_timestamp)
            """,
            [
                call_id,
                sim_date,
                role,
                model,
                json.dumps({"reasoning_effort": reasoning}),
            ],
        )

    decisions = [
        ("DEC-CEO", "ceo", "ceo_decision", "CALL-CEO"),
        (
            "DEC-WAREHOUSE",
            "warehouse",
            "warehouse_plan",
            "CALL-WAREHOUSE",
        ),
        ("DEC-FINANCE", "finance", "finance_plan", None),
    ]
    for decision_id, role, decision_type, call_id in decisions:
        conn.execute(
            """
            INSERT INTO ground_truth.decisions
            (decision_id, sim_date, agent_role, decision_type, payload,
             rationale, memo_summary, llm_call_id)
            VALUES (?, ?, ?, ?, '{}', '', '', ?)
            """,
            [decision_id, sim_date, role, decision_type, call_id],
        )

    failures = SCRIPT["_runtime_model_policy_failures"](
        conn,
        sim_date,
        sim_date,
        expected_model,
    )

    assert len(failures) == 4
    assert any(
        "warehouse used model=openai/gpt-5.6-luna reasoning=high"
        in failure
        for failure in failures
    )
    assert any(
        "dm used model=openai/gpt-5.6-luna reasoning=low"
        in failure
        for failure in failures
    )
    assert any("warehouse has 1 decision(s)" in failure for failure in failures)
    assert any(
        "finance has 1 decision(s)" in failure
        for failure in failures
    )
    assert not any("ceo has" in failure for failure in failures)
    conn.close()


def test_determinism_evidence_requires_each_scheduled_checkpoint(tmp_path):
    conn = init_db(tmp_path / "determinism.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    run_id = conn.execute("SELECT run_id FROM sim.state WHERE id = 1").fetchone()[0]
    checkpoint_root = tmp_path / "checkpoints"
    settings = Settings().model_copy(
        update={
            "checkpoints": Settings().checkpoints.model_copy(
                update={"enabled": True, "root": str(checkpoint_root)}
            )
        }
    )
    write_checkpoint(conn, settings, cadence, run_id=run_id)
    run_tick(conn, 7, run_sanity=False)
    next_cadence = cadence + 7 * date.resolution
    write_checkpoint(conn, settings, next_cadence, run_id=run_id)
    output = tmp_path / "deterministic-replay-evidence.json"

    evidence, failures = SCRIPT["_write_determinism_evidence"](
        conn, output, checkpoint_root, cadence, next_cadence
    )

    assert failures == []
    assert evidence["missing_checkpoints"] == []
    assert evidence["checkpoints"][0]["sim_date"] == cadence
    assert evidence["runtime_replay"]["status"] == "passed"
    assert evidence["runtime_replay"]["replayed_date"] == cadence + 6 * date.resolution
    assert evidence["runtime_replay"]["mismatched_tables"] == []
    assert evidence["runtime_replay"]["integrity_checks"][-1] == (
        "supplier_quote_integrity.assert_day_commit_consistent"
    )
    assert set(evidence["canonical_table_fingerprints"]) == set(
        SCRIPT["FINGERPRINT_TABLES"]
    )
    assert SCRIPT["FINGERPRINT_TABLES"] == tuple(
        dict.fromkeys(
            (
                *(table for table, _date_column in ENGINE_OUTPUT_TABLES),
                *REPLAY_VERIFICATION_TABLES,
                "sim.state",
            )
        )
    )
    conn.close()


def test_replay_fingerprint_normalizes_json_storage_whitespace(tmp_path):
    conn = init_db(tmp_path / "json-fingerprint.duckdb")
    sim_date = date(2026, 4, 6)
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary, llm_call_id)
        VALUES ('DEC-JSON', ?, 'supply_chain', 'supply_plan', ?,
                '', '', NULL)
        """,
        [sim_date, '{"a": 1, "nested": [2, 3]}'],
    )
    formatted = _table_fingerprint(
        conn,
        "ground_truth.decisions",
        sim_date,
        sim_date,
        full_table=True,
    )

    conn.execute(
        "UPDATE ground_truth.decisions SET payload = ? "
        "WHERE decision_id = 'DEC-JSON'",
        ['{"a":1,"nested":[2,3]}'],
    )
    compact = _table_fingerprint(
        conn,
        "ground_truth.decisions",
        sim_date,
        sim_date,
        full_table=True,
    )
    assert compact == formatted

    conn.execute(
        "UPDATE ground_truth.decisions SET payload = ? "
        "WHERE decision_id = 'DEC-JSON'",
        ['{"a":1,"nested":[2,4]}'],
    )
    changed = _table_fingerprint(
        conn,
        "ground_truth.decisions",
        sim_date,
        sim_date,
        full_table=True,
    )
    assert changed != compact
    conn.close()


def test_bounded_replay_detects_omitted_order_and_warehouse_table_drift(
    tmp_path,
    monkeypatch,
):
    conn = init_db(tmp_path / "determinism-drift.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    run_id = conn.execute("SELECT run_id FROM sim.state WHERE id = 1").fetchone()[0]
    checkpoint_root = tmp_path / "checkpoints"
    settings = Settings().model_copy(
        update={
            "checkpoints": Settings().checkpoints.model_copy(
                update={"enabled": True, "root": str(checkpoint_root)}
            )
        }
    )
    run_tick(conn, 7, run_sanity=False)
    checkpoint_date = cadence + 7 * date.resolution
    checkpoint_path = write_checkpoint(
        conn,
        settings,
        checkpoint_date,
        run_id=run_id,
    )
    assert checkpoint_path is not None
    original_run_tick = SCRIPT["run_tick"]

    def run_tick_with_prior_state_drift(replay_conn, *args, **kwargs):
        result = original_run_tick(replay_conn, *args, **kwargs)
        replay_conn.execute(
            "UPDATE dtc.orders SET promo_code = 'REPLAY-DRIFT' WHERE order_id = "
            "(SELECT arg_min(order_id, sim_date) FROM dtc.orders)"
        )
        replay_conn.execute(
            "UPDATE ops.warehouse_shifts SET headcount_scheduled = "
            "headcount_scheduled + 1 WHERE sim_date = "
            "(SELECT min(sim_date) FROM ops.warehouse_shifts)"
        )
        return result

    monkeypatch.setitem(
        SCRIPT["_bounded_checkpoint_replay"].__globals__,
        "run_tick",
        run_tick_with_prior_state_drift,
    )
    evidence, failures = SCRIPT["_bounded_checkpoint_replay"](
        [
            {
                "sim_date": checkpoint_date,
                "path": str(checkpoint_path),
                "bytes": checkpoint_path.stat().st_size,
            }
        ],
        cadence,
        checkpoint_date,
        tmp_path,
    )

    assert evidence["status"] == "failed"
    assert evidence["fingerprint_scope"].startswith("complete contents")
    assert set(evidence["mismatched_tables"]) >= {
        "dtc.orders",
        "ops.warehouse_shifts",
    }
    assert failures == [
        "deterministic checkpoint replay fingerprint mismatch: "
        + ", ".join(evidence["mismatched_tables"])
    ]
    conn.close()


def test_determinism_evidence_fails_without_an_actual_replay_boundary(tmp_path):
    conn = init_db(tmp_path / "no-replay.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    run_id = conn.execute("SELECT run_id FROM sim.state WHERE id = 1").fetchone()[0]
    checkpoint_root = tmp_path / "checkpoints"
    settings = Settings().model_copy(
        update={
            "checkpoints": Settings().checkpoints.model_copy(
                update={"enabled": True, "root": str(checkpoint_root)}
            )
        }
    )
    write_checkpoint(conn, settings, cadence, run_id=run_id)

    evidence, failures = SCRIPT["_write_determinism_evidence"](
        conn,
        tmp_path / "evidence.json",
        checkpoint_root,
        cadence,
        cadence,
    )

    assert evidence["runtime_replay"]["status"] == "failed"
    assert any("no eligible checkpoint boundary" in failure for failure in failures)
    conn.close()


def test_acceptance_fill_finding_requires_persisted_owned_business_chain(
    tmp_path,
):
    conn = init_db(tmp_path / "classified-sanity.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    end = opening + 7 * date.resolution
    record_event(
        conn,
        event_id="EVT-CLASSIFIED-PROMISE-MISS",
        sim_date=opening,
        workflow="order_to_cash",
        event_type="shipment_promise_missed",
        actor_type="system",
        actor_id="fulfillment",
        causation_type="wholesale_order",
        causation_id="WO-CLASSIFIED",
        correlation_id="WO-CLASSIFIED",
        document_type="wholesale_order",
        document_id="WO-CLASSIFIED",
        outcome="exception",
        reason_code="promise_missed",
    )
    message = "wholesale fill rate 31.0% is implausibly low (< 70%)"
    integrity = (
        f"{end} sanity: fill_rate_band: {message} "
        '{"ordered": 100, "shipped": 31}'
    )
    chain = ExceptionChain(
        exception_id="wholesale_deterioration:ACC-001",
        category="wholesale_deterioration",
        owner_role="sales",
        cadence="monthly",
        subject="ACC-001",
        first_observed=opening,
        last_observed=end,
        observations=[{"evidence": {"chargebacks": 1000}}],
        attempts=[{"outcome": "persisted", "feedback_visible": True}],
        resolved=False,
        deadlocked=False,
        invisible=False,
        unexplained=False,
    )
    preliminary_gate = SimpleNamespace(
        integrity_findings=[integrity],
        chains=[chain],
    )

    classified = SCRIPT["_classify_acceptance_findings"](
        conn,
        [
            Finding(
                check="fill_rate_band",
                severity="warn",
                message=message,
                detail={"ordered": 100, "shipped": 31},
            )
        ],
        preliminary_gate,
        opening,
        end,
    )

    assert classified[0]["status"] == "explained_terminal_business_outcome"
    assert classified[0]["integrity_finding"] == integrity
    assert classified[0]["evidence"]["persisted_service_outcomes"] == 1
    conn.close()
