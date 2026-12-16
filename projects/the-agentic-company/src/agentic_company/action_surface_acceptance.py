"""Fresh, checkpointed 35-day live-agent acceptance run.

The executable wrapper is scripts/run_action_surface_acceptance.py. Runtime,
manifest, artifact, and deterministic replay helpers live in focused modules.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from dotenv import load_dotenv

from agentic_company.action_surface import (
    classify_resumable_line_stop,
    run_gate,
    write_artifacts,
)
from agentic_company.action_surface_acceptance_replay import (
    FINGERPRINT_TABLES,
    _bounded_checkpoint_replay,
    _table_fingerprint,
    _write_determinism_evidence,
)
from agentic_company.action_surface_acceptance_support import (
    ACCEPTANCE_MAX_OUTPUT_TOKENS,
    ACCEPTANCE_MODEL,
    ACCEPTANCE_REASONING,
    COMPLETION_ARTIFACT_NAMES,
    DEFAULT_ROOT,
    DURABLE_ARTIFACT_NAMES,
    LIVE_ROLES,
    MANIFEST_VERSION,
    PRIMARY_DB,
    _acceptance_window_failures,
    _export_internal_model_retries,
    _export_run_log,
    _invalidate_incomplete_outputs,
    _json_default,
    _load_run_ledger,
    _mark_runtime_segment_halted,
    _prepare_manifest,
    _record_runtime_segment,
    _reset_fresh_artifacts,
    _retry_key,
    _run_main_erp_audit,
    _runtime_model_policy_failures,
    _sha256_file,
    _source_fingerprint,
    _validate_isolated_database,
    _validate_resume_state_date,
    _write_post_window_briefing_evidence,
    _write_manifest,
    _write_run_ledger,
)
from agentic_company.agents import build_all_hooks
from agentic_company.agents.base import LineStopped
from agentic_company.checkpoints import build_before_day_hook
from agentic_company.config import apply_company_profile, load_settings, with_db_path
from agentic_company.db.migrate import init_db
from agentic_company.engine.sanity import Finding, run_sanity_suite
from agentic_company.erp import supplier_quote_integrity
from agentic_company.genesis import HISTORY_DAYS, load_profile_file, run_genesis
from agentic_company.simulation import run_tick
from agentic_company.state import read_state


class Tee:
    def __init__(self, *streams: TextIO):
        self.streams = streams

    def write(self, value: str) -> int:
        for stream in self.streams:
            stream.write(value)
            stream.flush()
        return len(value)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


def _args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument(
        "--profile-file", type=Path, default=Path("runs/genesis-profile.json")
    )
    parser.add_argument("--start-date", type=date.fromisoformat, default=date(2026, 4, 1))
    parser.add_argument("--days", type=int, default=35)
    parser.add_argument("--history-days", type=int, default=HISTORY_DAYS)
    parser.add_argument(
        "--model",
        default=ACCEPTANCE_MODEL,
        help=(
            "Structured-output model used by every live acceptance role. "
            f"Default: {ACCEPTANCE_MODEL}"
        ),
    )
    parser.add_argument("--artifact-dir", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--db", type=Path)
    run_mode = parser.add_mutually_exclusive_group()
    run_mode.add_argument(
        "--fresh",
        action="store_true",
        help="Replace the exact isolated database and checkpoint directory.",
    )
    run_mode.add_argument(
        "--resume",
        action="store_true",
        help="Resume an existing isolated run from its last committed day.",
    )
    parser.add_argument(
        "--provider-retries",
        type=int,
        default=3,
        help=(
            "Safe resumptions allowed per date/agent/purpose for "
            "provider/model-output line stops."
        ),
    )
    return parser.parse_args()


def _classify_genesis_findings(
    conn,
    findings: list[Finding],
    live_from: date,
) -> list[dict[str, Any]]:
    classified: list[dict[str, Any]] = []
    for finding in findings:
        item = {
            "scope": "genesis_history",
            "check": finding.check,
            "severity": finding.severity,
            "message": finding.message,
            "detail": finding.detail,
            "status": "unexplained",
            "explanation": None,
            "evidence": {},
        }
        if finding.check == "fill_rate_band":
            monthly = conn.execute(
                """
                SELECT strftime(order_date, '%Y-%m') AS month,
                       sum(qty_ordered)::BIGINT AS ordered,
                       sum(qty_shipped)::BIGINT AS shipped,
                       sum(qty_shipped)::DOUBLE / nullif(sum(qty_ordered), 0) AS fill
                FROM wholesale.wholesale_orders
                WHERE order_date < ?
                  AND status IN ('shipped', 'partial', 'cancelled')
                GROUP BY month ORDER BY fill, month LIMIT 1
                """,
                [live_from],
            ).fetchone()
            recovery = conn.execute(
                """
                SELECT sum(qty_ordered)::BIGINT AS ordered,
                       sum(qty_shipped)::BIGINT AS shipped,
                       sum(qty_shipped)::DOUBLE / nullif(sum(qty_ordered), 0) AS fill
                FROM wholesale.wholesale_orders
                WHERE order_date >= ? AND order_date < ?
                  AND status IN ('shipped', 'partial', 'cancelled')
                """,
                [live_from - timedelta(days=90), live_from],
            ).fetchone()
            cancellations = conn.execute(
                """
                SELECT count(*) FROM workflow.events
                WHERE workflow = 'order_to_cash'
                  AND event_type = 'order_cancelled'
                  AND reason_code = 'promise_missed'
                  AND sim_date < ?
                """,
                [live_from],
            ).fetchone()[0]
            item["evidence"] = {
                "worst_month": {
                    "month": monthly[0],
                    "ordered": int(monthly[1] or 0),
                    "shipped": int(monthly[2] or 0),
                    "fill_rate": float(monthly[3] or 0),
                }
                if monthly
                else None,
                "trailing_90d_recovery": {
                    "ordered": int(recovery[0] or 0),
                    "shipped": int(recovery[1] or 0),
                    "fill_rate": float(recovery[2] or 0),
                },
                "persisted_promise_missed_cancellations": int(cancellations),
            }
            if (
                monthly
                and float(monthly[3] or 0) < 0.70
                and float(recovery[2] or 0) >= 0.95
                and cancellations > 0
            ):
                item["status"] = "explained_business_history"
                item["explanation"] = (
                    "A concentrated seasonal order spike exhausted inventory; "
                    "the resulting promise-missed cancellations are persisted "
                    "business outcomes, and the following 90-day order cohorts "
                    "recovered above 95% fill. The plausibility band remains "
                    "unchanged."
                )
        classified.append(item)
    return classified


def _classify_acceptance_findings(
    conn,
    findings: list[Finding],
    preliminary_gate,
    start_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    """Classify only findings proved to be persisted terminal business outcomes."""
    classified: list[dict[str, Any]] = []
    raw_integrity = list(preliminary_gate.integrity_findings)
    wholesale_chains = [
        chain
        for chain in preliminary_gate.chains
        if chain.category in {"wholesale_deterioration", "material_chargebacks"}
    ]
    complete_wholesale_chains = bool(wholesale_chains) and all(
        not chain.invisible and not chain.unexplained and not chain.deadlocked
        for chain in wholesale_chains
    )
    active_wholesale_chains = [
        chain.exception_id for chain in wholesale_chains if not chain.resolved
    ]
    service_outcomes = conn.execute(
        """
        SELECT count(*) FROM workflow.events
        WHERE sim_date BETWEEN ? AND ?
          AND workflow = 'order_to_cash'
          AND event_type IN (
              'shipment_promise_missed',
              'order_cancelled',
              'chargeback_issued'
          )
        """,
        [start_date, end_date],
    ).fetchone()[0]
    persisted_chargebacks = sum(
        float(observation.get("evidence", {}).get("chargebacks") or 0)
        for chain in wholesale_chains
        for observation in chain.observations
    )
    for finding in findings:
        integrity_finding = next(
            (
                value
                for value in raw_integrity
                if f": {finding.check}: {finding.message}" in value
            ),
            None,
        )
        item = {
            "scope": "acceptance_window",
            "check": finding.check,
            "severity": finding.severity,
            "message": finding.message,
            "detail": finding.detail,
            "status": "unexplained",
            "explanation": None,
            "evidence": {},
            "integrity_finding": integrity_finding,
        }
        if finding.check == "fill_rate_band":
            item["evidence"] = {
                "persisted_service_outcomes": int(service_outcomes),
                "persisted_chargebacks": round(persisted_chargebacks, 2),
                "complete_wholesale_exception_chains": [
                    chain.exception_id for chain in wholesale_chains
                ],
                "active_terminal_chains": active_wholesale_chains,
            }
            if (
                integrity_finding
                and service_outcomes > 0
                and persisted_chargebacks > 0
                and complete_wholesale_chains
                and active_wholesale_chains
            ):
                item["status"] = "explained_terminal_business_outcome"
                item["explanation"] = (
                    "The low fill rate is a persisted business failure with "
                    "missed-promise, cancellation, and chargeback outcomes. "
                    "The responsible agents saw the account deterioration and "
                    "completed typed attempt/outcome/feedback chains; unresolved "
                    "service risk remains an explicit terminal outcome at the "
                    "window boundary. The plausibility band was not changed."
                )
        classified.append(item)
    return classified


def _append_completion_report(
    report_path: Path,
    *,
    runtime_total: float,
    runtime_segments: list[dict[str, Any]],
    retries: list[dict[str, Any]],
    internal_retries: list[dict[str, Any]],
    genesis_live_from: date,
    erp_audit: dict[str, Any],
    erp_audit_path: Path,
    sanity_path: Path,
    determinism: dict[str, Any],
    manifest: dict[str, Any],
    genesis_sanity: list[dict[str, Any]],
    exception_chains: list[Any],
) -> None:
    retry_classes: dict[str, int] = {}
    for retry in internal_retries:
        classification = str(retry["classification"])
        retry_classes[classification] = (
            retry_classes.get(classification, 0) + 1
        )
    with report_path.open("a", encoding="utf-8") as report:
        report.write(
            "\n## Runtime and resumptions\n\n"
            f"- Runtime: {runtime_total:.1f} cumulative active seconds "
            f"across {len(runtime_segments)} invocation(s).\n"
            "- Transient model/provider resumptions: "
            f"{sum(bool(item.get('retried')) for item in retries)} "
            f"(`model-retries.json`).\n"
            "- Failed internal provider/validation round trips: "
            f"{len(internal_retries)} "
            f"(`model-round-trip-retries.json`): "
            f"`{json.dumps(retry_classes, sort_keys=True)}`.\n"
            f"- Genesis live-from date: {genesis_live_from}.\n"
            "- Exhaustive P2P, O2C, and supplier-quote lifecycle "
            "integrity audits plus financing, catalog, and headcount controls: "
            f"{erp_audit['status']} "
            f"(`{erp_audit_path.name}`).\n"
            f"- Sanity classification ledger: `{sanity_path.name}`.\n"
            "- Deterministic replay evidence: "
            "`deterministic-replay-evidence.json`; "
            f"{len(determinism['checkpoints'])}/"
            f"{len(determinism['expected_checkpoint_dates'])} "
            "scheduled checkpoints present; bounded persisted-state "
            "ERP replay "
            f"{determinism['runtime_replay']['status']} "
            f"for {determinism['runtime_replay'].get('replayed_date', 'n/a')}.\n"
            "- Run manifest: `acceptance-manifest.json`; "
            f"mixed code/config={bool(manifest.get('mixed_code_or_config'))}.\n"
        )
        if genesis_sanity:
            report.write("\n### Genesis-history sanity findings\n\n")
            for finding in genesis_sanity:
                report.write(
                    f"- **{finding['status']}** — "
                    f"{finding['check']}: {finding['message']}"
                )
                if finding["explanation"]:
                    report.write(f" {finding['explanation']}")
                report.write("\n")
        report.write("\n## Unresolved terminal business outcomes\n\n")
        unresolved = [chain for chain in exception_chains if not chain.resolved]
        if not unresolved:
            report.write("- None.\n")
        for chain in unresolved:
            if chain.deadlocked:
                status = "deadlocked"
            elif chain.invisible:
                status = "invisible to owner"
            elif chain.unexplained:
                status = "no complete attempt/outcome/feedback chain"
            else:
                status = "active at the acceptance boundary"
            latest = chain.attempts[-1] if chain.attempts else {}
            latest_outcome = latest.get("outcome") or "no persisted outcome"
            latest_reason = latest.get("outcome_reason")
            if latest_reason:
                latest_outcome = f"{latest_outcome} / {latest_reason}"
            report.write(
                f"- `{chain.exception_id}` — {status}; owner="
                f"`{chain.owner_role}`; last observed={chain.last_observed}; "
                f"latest outcome=`{latest_outcome}`.\n"
            )


def main() -> int:
    args = _args()
    window_failures = _acceptance_window_failures(args.start_date, args.days)
    if window_failures:
        raise SystemExit(
            "acceptance window contract not met:\n"
            + "\n".join(f"  - {failure}" for failure in window_failures)
        )
    artifact_dir = args.artifact_dir.resolve()
    db_path = (args.db or (artifact_dir / "company.duckdb")).resolve()
    if not args.profile_file.exists():
        raise SystemExit(f"saved Genesis profile not found: {args.profile_file}")
    _validate_isolated_database(db_path)
    if db_path.exists() and not (args.fresh or args.resume):
        raise SystemExit(
            f"{db_path} exists; pass --resume to continue or --fresh to replace it"
        )
    if args.resume and not db_path.exists():
        raise SystemExit(f"cannot resume missing isolated database: {db_path}")

    checkpoint_root = artifact_dir / "checkpoints"
    starting_fresh = args.fresh or not db_path.exists()
    artifact_dir.mkdir(parents=True, exist_ok=True)
    if starting_fresh:
        # Invalidate the old proof before any destructive replacement step.
        # If unlinking a database/WAL or pruning checkpoints then fails, no
        # prior PASS report can survive beside a partially reset run.
        _reset_fresh_artifacts(artifact_dir)
        if db_path.exists():
            db_path.unlink()
        Path(f"{db_path}.wal").unlink(missing_ok=True)
        if checkpoint_root.exists():
            shutil.rmtree(checkpoint_root)

    load_dotenv()
    settings = with_db_path(load_settings(args.config), db_path)
    settings = settings.model_copy(
        update={
            "models": settings.models.model_copy(
                update={
                    **{role: args.model for role in LIVE_ROLES},
                    # Acceptance deliberately stress-tests the entire live
                    # action surface at high effort. Normal sim configuration
                    # remains CEO/DM high and the six operating roles low.
                    "reasoning": ACCEPTANCE_REASONING,
                }
            ),
            "agents": settings.agents.model_copy(
                update={
                    "enabled": True,
                    "on_error": "halt",
                    "verbose": True,
                    # Reasoning tokens share the provider completion cap. The
                    # live catalog advertises 65,535 for this model; 64K leaves
                    # room for the provider boundary and prevents an otherwise
                    # valid long operational turn from truncating its JSON.
                    "max_output_tokens": max(
                        settings.agents.max_output_tokens,
                        ACCEPTANCE_MAX_OUTPUT_TOKENS,
                    ),
                }
            ),
            "checkpoints": settings.checkpoints.model_copy(
                update={"enabled": True, "root": str(checkpoint_root)}
            ),
        }
    )
    if settings.agents.on_error != "halt" or not settings.agents.enabled:
        raise SystemExit("acceptance requires agents enabled and on_error=halt")
    if (
        not settings.checkpoints.enabled
        or Path(settings.checkpoints.root).resolve()
        != checkpoint_root.resolve()
    ):
        raise SystemExit(
            "acceptance requires checkpoints enabled in its isolated root"
        )
    manifest_path = artifact_dir / "acceptance-manifest.json"
    terminal_log = artifact_dir / "full.log"
    retry_path = artifact_dir / "model-retries.json"
    genesis_sanity_path = artifact_dir / "genesis-sanity-findings.json"
    run_mode = "resume" if args.resume else "fresh"
    manifest = _prepare_manifest(
        manifest_path,
        args,
        db_path,
        mode=run_mode,
    )
    # Once this invocation is accepted, no prior report or ledger may continue
    # to advertise PASS while the new segment is running or halted.
    _invalidate_incomplete_outputs(artifact_dir)
    try:
        if args.resume:
            retries, prior_runtime, runtime_segments = _load_run_ledger(
                retry_path
            )
        else:
            retries, prior_runtime, runtime_segments = [], 0.0, []
            _write_run_ledger(
                retry_path,
                retries=retries,
                runtime_seconds=prior_runtime,
                runtime_segments=runtime_segments,
            )
    except BaseException as exc:
        _write_manifest(
            manifest_path,
            manifest,
            status=(
                "interrupted"
                if isinstance(exc, KeyboardInterrupt)
                else "halted"
            ),
            ended_at=datetime.now().astimezone().isoformat(),
            error=str(exc),
        )
        raise
    retry_counts: dict[tuple[str, str, str], int] = {}
    for prior_retry in retries:
        if prior_retry.get("retried"):
            key = _retry_key(prior_retry)
            retry_counts[key] = retry_counts.get(key, 0) + 1
    started = time.monotonic()
    segment_started_at = datetime.now().astimezone().isoformat()
    runtime_recorded = False
    completion_recorded = False
    log_mode = "a" if args.resume else "w"
    try:
        log_handle = terminal_log.open(log_mode, encoding="utf-8")
    except BaseException as exc:
        _write_manifest(
            manifest_path,
            manifest,
            status=(
                "interrupted"
                if isinstance(exc, KeyboardInterrupt)
                else "halted"
            ),
            ended_at=datetime.now().astimezone().isoformat(),
            error=str(exc),
        )
        raise
    with log_handle:
        tee_out = Tee(sys.stdout, log_handle)
        tee_err = Tee(sys.stderr, log_handle)
        with redirect_stdout(tee_out), redirect_stderr(tee_err):
            mode = "Resuming" if args.resume else "Fresh"
            print(
                f"{mode} live-agent acceptance: {args.start_date} for "
                f"{args.days} days using {args.profile_file} with "
                f"{args.model} -> {db_path}"
            )
            conn = None
            try:
                conn = init_db(db_path)
                profile = load_profile_file(str(args.profile_file))
                if not args.resume:
                    genesis = run_genesis(
                        conn,
                        settings,
                        profile=profile,
                        start_date=args.start_date,
                        history_days=args.history_days,
                        progress=print,
                    )
                    genesis_live_from = genesis.live_from
                    genesis_findings = (
                        list(genesis.tick.findings)
                        if genesis.tick is not None
                        else []
                    )
                    genesis_sanity = _classify_genesis_findings(
                        conn, genesis_findings, genesis_live_from
                    )
                    genesis_sanity_path.write_text(
                        json.dumps(
                            genesis_sanity,
                            indent=2,
                            sort_keys=True,
                            default=_json_default,
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                else:
                    genesis_live_from = args.start_date
                    genesis_sanity = (
                        json.loads(
                            genesis_sanity_path.read_text(encoding="utf-8")
                        )
                        if genesis_sanity_path.exists()
                        else []
                    )
                state = read_state(conn)
                assert state is not None
                target_end = args.start_date + timedelta(days=args.days - 1)
                _validate_resume_state_date(
                    state.sim_date,
                    args.start_date,
                    target_end,
                )
                saved_company = str(state.company_profile.get("brand", ""))
                if saved_company != profile.portfolio.company_name:
                    raise SystemExit(
                        "isolated database company does not match saved Genesis profile: "
                        f"{saved_company!r} != "
                        f"{profile.portfolio.company_name!r}"
                    )
                settings = apply_company_profile(settings, state.company_profile)
                hooks = build_all_hooks(settings)
                while True:
                    state = read_state(conn)
                    assert state is not None
                    remaining = (target_end - state.sim_date).days
                    if remaining <= 0:
                        break
                    try:
                        result = run_tick(
                            conn,
                            remaining,
                            settings=settings,
                            on_weekly_agents=hooks.weekly,
                            on_monthly_sop=hooks.monthly,
                            on_quarterly=hooks.quarterly,
                            on_after_day=hooks.after_day,
                            on_before_day=build_before_day_hook(settings, state.run_id),
                            run_sanity=False,
                            echo_sanity=False,
                            progress=lambda day, index, total: print(
                                f"  [{index:>3}/{total}] {day}"
                            ),
                        )
                    except LineStopped as exc:
                        can_retry, classification = classify_resumable_line_stop(exc)
                        retry_key = (
                            exc.sim_date.isoformat(),
                            exc.role,
                            exc.purpose,
                        )
                        prior_resumptions = retry_counts.get(retry_key, 0)
                        retry = {
                            "sim_date": exc.sim_date,
                            "role": exc.role,
                            "purpose": exc.purpose,
                            "classification": classification,
                            "cause_type": type(exc.cause).__name__,
                            "message": str(exc.cause),
                            "retried": can_retry
                            and prior_resumptions < args.provider_retries,
                        }
                        if retry["retried"]:
                            retry["resume_attempt"] = prior_resumptions + 1
                        retries.append(retry)
                        _write_run_ledger(
                            retry_path,
                            retries=retries,
                            runtime_seconds=(
                                prior_runtime + time.monotonic() - started
                            ),
                            runtime_segments=runtime_segments,
                        )
                        if not retry["retried"]:
                            raise
                        retry_counts[retry_key] = prior_resumptions + 1
                        print(
                            f"Transient {classification} on {exc.sim_date}; "
                            "resuming rolled-back decision "
                            f"({prior_resumptions + 1}/"
                            f"{args.provider_retries})."
                        )

                erp_audit_path = artifact_dir / "erp-integrity-audit.json"
                erp_audit = _run_main_erp_audit(
                    conn,
                    erp_audit_path,
                    db_path=db_path,
                    through_date=target_end,
                )
                live_findings = run_sanity_suite(
                    conn, args.start_date, target_end, echo=True
                )
                post_window_briefings = _write_post_window_briefing_evidence(
                    conn,
                    artifact_dir / "post-window-briefing-evidence.json",
                    end_date=target_end,
                    settings=settings,
                )
                preliminary_gate = run_gate(
                    conn,
                    args.start_date,
                    target_end,
                    post_window_briefings=post_window_briefings,
                )
                acceptance_sanity = _classify_acceptance_findings(
                    conn,
                    live_findings,
                    preliminary_gate,
                    args.start_date,
                    target_end,
                )
                explained_integrity = {
                    item["integrity_finding"]: item
                    for item in acceptance_sanity
                    if item["status"] != "unexplained"
                    and item["integrity_finding"]
                }
                gate = run_gate(
                    conn,
                    args.start_date,
                    target_end,
                    explained_integrity_findings=explained_integrity,
                    post_window_briefings=post_window_briefings,
                )
                sanity_path = artifact_dir / "sanity-findings.json"
                sanity_path.write_text(
                    json.dumps(
                        {
                            "genesis": genesis_sanity,
                            "acceptance_window": acceptance_sanity,
                        },
                        indent=2,
                        sort_keys=True,
                        default=_json_default,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                _export_run_log(conn, artifact_dir / "run-log.jsonl")
                internal_retries = _export_internal_model_retries(
                    conn,
                    artifact_dir / "model-round-trip-retries.json",
                    args.start_date,
                    target_end,
                )
                determinism, determinism_failures = _write_determinism_evidence(
                    conn,
                    artifact_dir / "deterministic-replay-evidence.json",
                    checkpoint_root,
                    args.start_date,
                    target_end,
                    settings=settings,
                )
                completion_config_sha = (
                    _sha256_file(args.config.resolve())
                    if args.config.exists()
                    else None
                )
                opening_segment = manifest.get("segments", [{}])[-1]
                manifest["completion_fingerprint"] = {
                    "source_sha256": determinism["source_sha256"],
                    "config_sha256": completion_config_sha,
                }
                if (
                    opening_segment.get("source_sha256")
                    != determinism["source_sha256"]
                    or opening_segment.get("config_sha256")
                    != completion_config_sha
                ):
                    manifest["mixed_code_or_config"] = True
                elapsed = time.monotonic() - started
                sanity_failures = [
                    finding
                    for finding in acceptance_sanity
                    if finding["status"] == "unexplained"
                ] + [
                    finding
                    for finding in genesis_sanity
                    if finding["status"] == "unexplained"
                ]
                additional_failures = [
                    f"unexplained {finding['scope']} sanity finding "
                    f"{finding['check']}: {finding['message']}"
                    for finding in sanity_failures
                ]
                additional_failures.extend(
                    _runtime_model_policy_failures(
                        conn,
                        args.start_date,
                        target_end,
                        args.model,
                    )
                )
                additional_failures.extend(determinism_failures)
                if manifest.get("mixed_code_or_config"):
                    additional_failures.append(
                        "run resumed across code/config fingerprints; "
                        "a fresh single-revision proof is required"
                    )
                acceptance_passed = gate.ok and not additional_failures
                ledger_path, report_path = write_artifacts(
                    gate,
                    artifact_dir,
                    overall_ok=acceptance_passed,
                    additional_failures=additional_failures,
                )
                runtime_total = _record_runtime_segment(
                    retry_path,
                    retries=retries,
                    prior_runtime_seconds=prior_runtime,
                    runtime_segments=runtime_segments,
                    elapsed_seconds=elapsed,
                    started_at=segment_started_at,
                    mode=run_mode,
                    status="passed" if acceptance_passed else "failed",
                )
                runtime_recorded = True
                _append_completion_report(
                    report_path,
                    runtime_total=runtime_total,
                    runtime_segments=runtime_segments,
                    retries=retries,
                    internal_retries=internal_retries,
                    genesis_live_from=genesis_live_from,
                    erp_audit=erp_audit,
                    erp_audit_path=erp_audit_path,
                    sanity_path=sanity_path,
                    determinism=determinism,
                    manifest=manifest,
                    genesis_sanity=genesis_sanity,
                    exception_chains=gate.chains,
                )
                _write_manifest(
                    manifest_path,
                    manifest,
                    status="passed" if acceptance_passed else "failed",
                    completed_at=datetime.now().astimezone().isoformat(),
                    final_run_id=read_state(conn).run_id,
                    final_sim_date=read_state(conn).sim_date,
                )
                print(f"Database: {db_path}")
                print(f"Terminal log: {terminal_log}")
                print(f"Ledger: {ledger_path}")
                print(f"Report: {report_path}")
                print(f"Gate: {'PASS' if acceptance_passed else 'FAIL'}")
                if sanity_failures:
                    print(f"Sanity findings: {len(sanity_failures)}")
                for failure in gate.failures:
                    print(f"  - {failure}")
                completion_recorded = True
                return 0 if acceptance_passed else 1
            finally:
                if conn is not None:
                    conn.close()
                if not completion_recorded:
                    elapsed = time.monotonic() - started
                    exc = sys.exc_info()[1]
                    halted_status = (
                        "interrupted"
                        if isinstance(exc, KeyboardInterrupt)
                        else "halted"
                    )
                    halt_error = (
                        str(exc) if exc else "run ended before acceptance"
                    )
                    # Remove PASS-bearing outputs before any cleanup write that
                    # could itself fail (for example, a full disk).
                    _invalidate_incomplete_outputs(
                        artifact_dir,
                        preserve_failed_erp_audit=True,
                    )
                    if not runtime_recorded:
                        _record_runtime_segment(
                            retry_path,
                            retries=retries,
                            prior_runtime_seconds=prior_runtime,
                            runtime_segments=runtime_segments,
                            elapsed_seconds=elapsed,
                            started_at=segment_started_at,
                            mode=run_mode,
                            status=halted_status,
                            error=halt_error,
                        )
                    else:
                        _mark_runtime_segment_halted(
                            retry_path,
                            retries=retries,
                            prior_runtime_seconds=prior_runtime,
                            runtime_segments=runtime_segments,
                            elapsed_seconds=elapsed,
                            status=halted_status,
                            error=halt_error,
                        )
                    _write_manifest(
                        manifest_path,
                        manifest,
                        status=halted_status,
                        ended_at=datetime.now().astimezone().isoformat(),
                        error=halt_error,
                    )


if __name__ == "__main__":
    raise SystemExit(main())
