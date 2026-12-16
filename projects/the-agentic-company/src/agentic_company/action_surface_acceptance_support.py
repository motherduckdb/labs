"""Manifest, artifact, runtime, and policy helpers for acceptance runs."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from agentic_company.agents import dashboards
from agentic_company.config import Settings
from agentic_company.erp import (
    catalog,
    financing,
    headcount,
    procure_to_pay_integrity,
    supplier_quote_integrity,
)
from agentic_company.erp.order_to_cash_integrity import (
    assert_consistent as assert_o2c_consistent,
)
from agentic_company.engine.simtime import (
    is_first_monday,
    is_monday,
    is_quarter_start,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ROOT = Path("runs/action-surface-acceptance")
PRIMARY_DB = (REPOSITORY_ROOT / "data" / "company.duckdb").resolve()
ACCEPTANCE_MAX_OUTPUT_TOKENS = 64_000
ACCEPTANCE_MODEL = "openai/gpt-5.6-luna"
LIVE_ROLES = (
    "ceo",
    "sales",
    "product",
    "marketing",
    "supply_chain",
    "warehouse",
    "finance",
    "dm",
)
ACCEPTANCE_REASONING = {
    role: "high" if role in {"ceo", "dm"} else "low"
    for role in LIVE_ROLES
}
DURABLE_ARTIFACT_NAMES = (
    "action-surface-report.md",
    "exception-action-outcome-ledger.json",
    "full.log",
    "genesis-sanity-findings.json",
    "acceptance-manifest.json",
    "deterministic-replay-evidence.json",
    "erp-integrity-audit.json",
    "model-round-trip-retries.json",
    "model-retries.json",
    "post-window-briefing-evidence.json",
    "run-log.jsonl",
    "sanity-findings.json",
)
# Outputs that can carry a pass/fail conclusion for the current invocation.
# The database, checkpoints, full log, Genesis evidence, retry ledger, and
# manifest survive a resume or halt; these derived outputs must not.
COMPLETION_ARTIFACT_NAMES = (
    "action-surface-report.md",
    "exception-action-outcome-ledger.json",
    "deterministic-replay-evidence.json",
    "erp-integrity-audit.json",
    "model-round-trip-retries.json",
    "post-window-briefing-evidence.json",
    "run-log.jsonl",
    "sanity-findings.json",
)
MANIFEST_VERSION = 1


def _json_default(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _acceptance_window_failures(start_date: date, days: int) -> list[str]:
    """Enforce the decision-calendar coverage promised by this acceptance."""
    if days <= 0:
        return ["window must contain a positive number of days"]
    dates = [start_date + timedelta(days=offset) for offset in range(days)]
    weekly = [sim_date for sim_date in dates if is_monday(sim_date)]
    monthly = [sim_date for sim_date in dates if is_first_monday(sim_date)]
    quarterly = [sim_date for sim_date in dates if is_quarter_start(sim_date)]
    failures = []
    if days != 35:
        failures.append(f"window must be exactly 35 days, got {days}")
    if len(weekly) != 5:
        failures.append(
            f"window must contain five weekly decision cycles, got {len(weekly)}"
        )
    if len(monthly) != 2:
        failures.append(
            f"window must contain two monthly S&OP cycles, got {len(monthly)}"
        )
    if len(quarterly) != 1:
        failures.append(
            f"window must span one quarter start, got {len(quarterly)}"
        )
    return failures


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_fingerprint() -> str:
    root = REPOSITORY_ROOT
    candidates = [
        path
        for path in (root / "src" / "agentic_company").rglob("*")
        if path.is_file() and path.suffix in {".py", ".sql"}
    ]
    candidates.extend(
        path
        for path in (
            root / "scripts" / "run_action_surface_acceptance.py",
            root / "pyproject.toml",
            root / "uv.lock",
        )
        if path.exists()
    )
    digest = hashlib.sha256()
    for path in sorted(set(candidates)):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _next_monday(after: date) -> date:
    candidate = after + timedelta(days=1)
    return candidate + timedelta(days=(7 - candidate.weekday()) % 7)


def _first_monday_of_next_month(after: date) -> date:
    if after.month == 12:
        candidate = date(after.year + 1, 1, 1)
    else:
        candidate = date(after.year, after.month + 1, 1)
    return candidate + timedelta(days=(7 - candidate.weekday()) % 7)


def _write_post_window_briefing_evidence(
    conn: duckdb.DuckDBPyConnection,
    path: Path,
    *,
    end_date: date,
    settings: Settings,
) -> list[dict[str, Any]]:
    """Render the next exact role briefings without extending business time.

    Rendering runs inside a transaction that is always rolled back.  This makes
    the evidence useful even if a future dashboard accidentally acquires a
    write, while the state/count checks make the non-mutating contract explicit
    in the artifact.
    """
    weekly_date = _next_monday(end_date)
    monthly_date = _first_monday_of_next_month(end_date)
    state_before = conn.execute(
        "SELECT sim_date, phase, run_id FROM sim.state WHERE id = 1"
    ).fetchone()
    if state_before is None or state_before[0] != end_date:
        raise RuntimeError(
            "post-window briefing evidence requires the completed acceptance "
            f"state on {end_date}, got {state_before!r}"
        )
    counts_before = {
        "decisions": int(
            conn.execute("SELECT count(*) FROM ground_truth.decisions").fetchone()[0]
        ),
        "llm_calls": int(
            conn.execute("SELECT count(*) FROM ground_truth.llm_calls").fetchone()[0]
        ),
        "workflow_events": int(
            conn.execute("SELECT count(*) FROM workflow.events").fetchone()[0]
        ),
    }
    records: list[dict[str, Any]] = []
    conn.execute("BEGIN TRANSACTION")
    try:
        for role in ("supply_chain", "marketing", "warehouse", "finance"):
            text = dashboards.render_briefing(
                role, conn, weekly_date, (), settings
            )
            records.append(
                {
                    "role": role,
                    "briefing_date": weekly_date,
                    "source_state_date": end_date,
                    "briefing_text": text,
                    "sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
            )
        for role in ("ceo", "sales", "product"):
            text = dashboards.render_briefing(
                role, conn, monthly_date, (), settings
            )
            records.append(
                {
                    "role": role,
                    "briefing_date": monthly_date,
                    "source_state_date": end_date,
                    "briefing_text": text,
                    "sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
            )
    finally:
        conn.execute("ROLLBACK")
    state_after = conn.execute(
        "SELECT sim_date, phase, run_id FROM sim.state WHERE id = 1"
    ).fetchone()
    counts_after = {
        "decisions": int(
            conn.execute("SELECT count(*) FROM ground_truth.decisions").fetchone()[0]
        ),
        "llm_calls": int(
            conn.execute("SELECT count(*) FROM ground_truth.llm_calls").fetchone()[0]
        ),
        "workflow_events": int(
            conn.execute("SELECT count(*) FROM workflow.events").fetchone()[0]
        ),
    }
    if state_after != state_before or counts_after != counts_before:
        raise RuntimeError(
            "post-window briefing rendering mutated acceptance state: "
            f"state {state_before!r} -> {state_after!r}; "
            f"counts {counts_before!r} -> {counts_after!r}"
        )
    payload = {
        "version": 1,
        "acceptance_end_date": end_date,
        "weekly_briefing_date": weekly_date,
        "monthly_briefing_date": monthly_date,
        "state_unchanged": True,
        "counts_before": counts_before,
        "counts_after": counts_after,
        "briefings": records,
    }
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=_json_default)
        + "\n",
        encoding="utf-8",
    )
    return records


def _manifest_inputs(
    args: argparse.Namespace,
    db_path: Path,
) -> dict[str, Any]:
    profile_path = args.profile_file.resolve()
    config_path = args.config.resolve()
    return {
        "start_date": args.start_date.isoformat(),
        "days": args.days,
        "end_date": (
            args.start_date + timedelta(days=args.days - 1)
        ).isoformat(),
        "history_days": args.history_days,
        "model": args.model,
        "reasoning": ACCEPTANCE_REASONING,
        "profile_path": str(profile_path),
        "profile_sha256": _sha256_file(profile_path),
        "db_path": str(db_path),
        "config_path": str(config_path),
    }


def _prepare_manifest(
    path: Path,
    args: argparse.Namespace,
    db_path: Path,
    *,
    mode: str,
) -> dict[str, Any]:
    inputs = _manifest_inputs(args, db_path)
    source = _source_fingerprint()
    config_path = args.config.resolve()
    config_sha = _sha256_file(config_path) if config_path.exists() else None
    segment = {
        "mode": mode,
        "started_at": datetime.now().astimezone().isoformat(),
        "source_sha256": source,
        "config_sha256": config_sha,
    }
    if mode == "fresh":
        manifest = {
            "version": MANIFEST_VERSION,
            "inputs": inputs,
            "segments": [segment],
            "mixed_code_or_config": False,
            "resume_without_manifest": False,
            "status": "running",
        }
    elif path.exists():
        manifest = json.loads(path.read_text(encoding="utf-8"))
        prior = manifest.get("inputs", {})
        for key in (
            "start_date",
            "days",
            "end_date",
            "history_days",
            "model",
            "reasoning",
            "profile_sha256",
            "db_path",
        ):
            prior_value = prior.get(key)
            if key == "reasoning" and isinstance(prior_value, str):
                # Early diagnostic manifests represented the acceptance-wide
                # all-role effort as one scalar. Preserve resumability while
                # migrating to the explicit per-role audit shape.
                prior_value = {role: prior_value for role in LIVE_ROLES}
            if prior_value != inputs.get(key):
                raise SystemExit(
                    f"resume input mismatch for {key}: "
                    f"{prior.get(key)!r} != {inputs.get(key)!r}"
                )
        manifest["inputs"] = inputs
        segments = manifest.setdefault("segments", [])
        prior_segment = segments[-1] if segments else {}
        changed = (
            prior_segment.get("source_sha256") != source
            or prior_segment.get("config_sha256") != config_sha
        )
        if changed:
            manifest["mixed_code_or_config"] = True
        segments.append(segment)
        manifest["status"] = "running"
    else:
        # Old diagnostic runs remain resumable after a product fix, but they can
        # never masquerade as the required single-revision fresh proof.
        manifest = {
            "version": MANIFEST_VERSION,
            "inputs": inputs,
            "segments": [segment],
            "mixed_code_or_config": True,
            "resume_without_manifest": True,
            "status": "running",
        }
    path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def _write_manifest(
    path: Path,
    manifest: dict[str, Any],
    **updates: Any,
) -> None:
    manifest.update(updates)
    path.write_text(
        json.dumps(
            manifest,
            indent=2,
            sort_keys=True,
            default=_json_default,
        )
        + "\n",
        encoding="utf-8",
    )


def _reset_fresh_artifacts(artifact_dir: Path) -> None:
    """Remove only outputs owned by a previous acceptance invocation."""
    for name in DURABLE_ARTIFACT_NAMES:
        (artifact_dir / name).unlink(missing_ok=True)


def _invalidate_incomplete_outputs(
    artifact_dir: Path,
    *,
    preserve_failed_erp_audit: bool = False,
) -> None:
    """Prevent an interrupted invocation from leaving a stale PASS artifact."""
    for name in COMPLETION_ARTIFACT_NAMES:
        path = artifact_dir / name
        if preserve_failed_erp_audit and name == "erp-integrity-audit.json":
            try:
                if json.loads(path.read_text(encoding="utf-8")).get(
                    "status"
                ) == "failed":
                    continue
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                pass
        path.unlink(missing_ok=True)


def _validate_isolated_database(db_path: Path) -> None:
    """Reject production DB through direct paths and filesystem aliases."""
    aliases_primary = db_path == PRIMARY_DB
    if not aliases_primary and db_path.exists() and PRIMARY_DB.exists():
        try:
            aliases_primary = db_path.samefile(PRIMARY_DB)
        except OSError:
            aliases_primary = False
    if aliases_primary:
        raise SystemExit("refusing to use data/company.duckdb for acceptance")


def _validate_resume_state_date(
    current_date: date,
    start_date: date,
    target_end: date,
) -> None:
    """A resumable acceptance DB must still be inside its declared window."""
    earliest = start_date - timedelta(days=1)
    if current_date < earliest or current_date > target_end:
        raise SystemExit(
            "isolated database state is outside the acceptance window: "
            f"{current_date} not in [{earliest}, {target_end}]"
        )


def _load_run_ledger(
    path: Path,
) -> tuple[list[dict[str, Any]], float, list[dict[str, Any]]]:
    if not path.exists():
        return [], 0.0, []
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return payload, 0.0, []
    if isinstance(payload, dict) and isinstance(payload.get("retries"), list):
        runtime = float(payload.get("runtime_seconds", 0.0))
        segments = payload.get("runtime_segments", [])
        if not isinstance(segments, list):
            raise SystemExit(f"invalid runtime segments in retry ledger: {path}")
        return payload["retries"], runtime, segments
    raise SystemExit(f"invalid retry ledger: {path}")


def _write_run_ledger(
    path: Path,
    *,
    retries: list[dict[str, Any]],
    runtime_seconds: float,
    runtime_segments: list[dict[str, Any]],
) -> None:
    path.write_text(
        json.dumps(
            {
                "runtime_seconds": round(runtime_seconds, 3),
                "runtime_segments": runtime_segments,
                "retries": retries,
            },
            indent=2,
            sort_keys=True,
            default=_json_default,
        )
        + "\n",
        encoding="utf-8",
    )


def _record_runtime_segment(
    path: Path,
    *,
    retries: list[dict[str, Any]],
    prior_runtime_seconds: float,
    runtime_segments: list[dict[str, Any]],
    elapsed_seconds: float,
    started_at: str,
    mode: str,
    status: str,
    error: str | None = None,
) -> float:
    segment: dict[str, Any] = {
        "mode": mode,
        "started_at": started_at,
        "ended_at": datetime.now().astimezone().isoformat(),
        "runtime_seconds": round(elapsed_seconds, 3),
        "status": status,
    }
    if error:
        segment["error"] = error
    runtime_segments.append(segment)
    total = prior_runtime_seconds + elapsed_seconds
    _write_run_ledger(
        path,
        retries=retries,
        runtime_seconds=total,
        runtime_segments=runtime_segments,
    )
    return total


def _mark_runtime_segment_halted(
    path: Path,
    *,
    retries: list[dict[str, Any]],
    prior_runtime_seconds: float,
    runtime_segments: list[dict[str, Any]],
    elapsed_seconds: float,
    status: str,
    error: str,
) -> None:
    """Replace a premature final status when later finalization halts."""
    if not runtime_segments:
        return
    segment = runtime_segments[-1]
    segment["ended_at"] = datetime.now().astimezone().isoformat()
    segment["runtime_seconds"] = round(elapsed_seconds, 3)
    segment["status"] = status
    segment["error"] = error
    _write_run_ledger(
        path,
        retries=retries,
        runtime_seconds=prior_runtime_seconds + elapsed_seconds,
        runtime_segments=runtime_segments,
    )


def _retry_key(item: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(item["sim_date"]),
        str(item["role"]),
        str(item["purpose"]),
    )


def _export_run_log(conn, path: Path) -> None:
    cursor = conn.execute(
        """
        SELECT log_id, sim_date, ts, level, component, message, detail
        FROM sim.run_log ORDER BY sim_date, ts, log_id
        """
    )
    names = [item[0] for item in cursor.description]
    with path.open("w", encoding="utf-8") as handle:
        for row in cursor.fetchall():
            handle.write(
                json.dumps(
                    dict(zip(names, row, strict=True)),
                    sort_keys=True,
                    default=_json_default,
                )
                + "\n"
            )


def _run_main_erp_audit(
    conn,
    path: Path,
    *,
    db_path: Path,
    through_date: date,
) -> dict[str, Any]:
    """Run and persist the full-history ERP audits used by the gate."""
    checks: list[dict[str, Any]] = []
    audit = {
        "version": 1,
        "scope": "full database history through acceptance completion",
        "database": str(db_path),
        "through_date": through_date,
        "audited_at": datetime.now().astimezone().isoformat(),
        "status": "running",
        "checks": checks,
    }
    for name, check in (
        (
            "procure_to_pay_integrity.assert_consistent",
            procure_to_pay_integrity.assert_consistent,
        ),
        (
            "order_to_cash_integrity.assert_consistent",
            assert_o2c_consistent,
        ),
        (
            "financing.assert_consistent",
            financing.assert_consistent,
        ),
        (
            "supplier_quote_integrity.assert_consistent",
            supplier_quote_integrity.assert_consistent,
        ),
        (
            "catalog.assert_consistent",
            catalog.assert_consistent,
        ),
        (
            "headcount.assert_consistent",
            headcount.assert_consistent,
        ),
    ):
        try:
            check(conn)
        except Exception as exc:
            checks.append(
                {
                    "check": name,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            audit["status"] = "failed"
            path.write_text(
                json.dumps(
                    audit,
                    indent=2,
                    sort_keys=True,
                    default=_json_default,
                )
                + "\n",
                encoding="utf-8",
            )
            raise
        checks.append({"check": name, "status": "passed"})
    audit["status"] = "passed"
    path.write_text(
        json.dumps(
            audit,
            indent=2,
            sort_keys=True,
            default=_json_default,
        )
        + "\n",
        encoding="utf-8",
    )
    return audit


def _model_retry_classification(
    error: str,
    finish_reason: str | None,
) -> str:
    lower = error.casefold()
    if "transport" in lower or "connection" in lower or "timeout" in lower:
        return "provider_transport"
    if finish_reason in {"length", "max_tokens", "max_output_tokens"}:
        return "provider_output_budget"
    if "validation error" in lower or "value error" in lower:
        return "typed_validation"
    if "parseable json" in lower or "response was empty" in lower:
        return "json_contract"
    return "model_or_provider"


def _export_internal_model_retries(
    conn,
    path: Path,
    start_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    cursor = conn.execute(
        """
        SELECT llm_call_id, sim_date, agent_role, model, purpose,
               try_cast(json_extract_string(request_json, '$.attempt') AS INTEGER)
                   AS attempt,
               finish_reason, input_tokens, output_tokens, latency_ms, error,
               created_at
        FROM ground_truth.llm_calls
        WHERE sim_date BETWEEN ? AND ? AND error IS NOT NULL
        ORDER BY sim_date, created_at, llm_call_id
        """,
        [start_date, end_date],
    )
    names = [item[0] for item in cursor.description]
    retries = []
    for row in cursor.fetchall():
        item = dict(zip(names, row, strict=True))
        item["classification"] = _model_retry_classification(
            str(item["error"] or ""),
            item.get("finish_reason"),
        )
        retries.append(item)
    path.write_text(
        json.dumps(
            retries,
            indent=2,
            sort_keys=True,
            default=_json_default,
        )
        + "\n",
        encoding="utf-8",
    )
    return retries


def _runtime_model_policy_failures(
    conn,
    start_date: date,
    end_date: date,
    expected_model: str,
) -> list[str]:
    """Prove the configured Luna role policy was actually used at runtime."""
    role_placeholders = ", ".join("?" for _ in LIVE_ROLES)
    reasoning_sql = (
        "coalesce(json_extract_string(request_json, "
        "'$.reasoning_effort'), 'unspecified')"
    )
    observed = conn.execute(
        f"""
        SELECT agent_role, model, {reasoning_sql} AS reasoning_effort,
               count(*)::BIGINT AS calls
        FROM ground_truth.llm_calls
        WHERE sim_date BETWEEN ? AND ?
          AND agent_role IN ({role_placeholders})
        GROUP BY agent_role, model, reasoning_effort
        ORDER BY agent_role, model, reasoning_effort
        """,
        [start_date, end_date, *LIVE_ROLES],
    ).fetchall()
    mismatches = [
        row
        for row in observed
        if (row[1] or "") != expected_model
        or row[2] != ACCEPTANCE_REASONING[row[0]]
    ]
    failures = [
        "runtime model policy mismatch: "
        f"{role} used model={model or '<missing>'} "
        f"reasoning={reasoning} for {int(calls)} call(s); "
        f"expected model={expected_model} "
        f"reasoning={ACCEPTANCE_REASONING[role]}"
        for role, model, reasoning, calls in mismatches
    ]

    reasoning_case = "CASE d.agent_role " + " ".join(
        f"WHEN '{role}' THEN '{ACCEPTANCE_REASONING[role]}'"
        for role in LIVE_ROLES
    ) + " END"
    missing_successes = conn.execute(
        f"""
        SELECT d.sim_date, d.agent_role, count(*)::BIGINT AS decisions
        FROM ground_truth.decisions d
        LEFT JOIN ground_truth.llm_calls c
          ON c.llm_call_id = d.llm_call_id
         AND c.error IS NULL
         AND c.model = ?
         AND coalesce(
             json_extract_string(c.request_json, '$.reasoning_effort'),
             'unspecified'
         ) = {reasoning_case}
        WHERE d.sim_date BETWEEN ? AND ?
          AND d.agent_role IN ({role_placeholders})
        GROUP BY d.sim_date, d.agent_role
        HAVING count(c.llm_call_id) = 0
        ORDER BY d.sim_date, d.agent_role
        """,
        [expected_model, start_date, end_date, *LIVE_ROLES],
    ).fetchall()
    failures.extend(
        "runtime model policy missing successful decision call: "
        f"{role} has {int(decisions)} decision(s) on {sim_date} but none "
        f"links to a successful {expected_model} "
        f"reasoning={ACCEPTANCE_REASONING[role]} call"
        for sim_date, role, decisions in missing_successes
    )
    return failures
