"""Deterministic checkpoint evidence for live-agent acceptance runs."""

from __future__ import annotations

import json
import shutil
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb

from agentic_company.action_surface_acceptance_support import (
    _json_default,
    _source_fingerprint,
)
from agentic_company.checkpoints import is_agent_day
from agentic_company.config import Settings
from agentic_company.engine.replay_state import REPLAY_VERIFICATION_TABLES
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
from agentic_company.simulation import ENGINE_OUTPUT_TABLES, run_tick
from agentic_company.state import read_state, write_state


# Replay evidence follows the engine's authoritative rewind surface so drift in
# ERP, warehouse, mutable-parent, and simulation-state tables cannot be omitted.
FINGERPRINT_TABLES = tuple(
    dict.fromkeys(
        (
            *(table for table, _date_column in ENGINE_OUTPUT_TABLES),
            *REPLAY_VERIFICATION_TABLES,
            "sim.state",
        )
    )
)


def _table_fingerprint(
    conn,
    table_name: str,
    start_date: date,
    end_date: date,
    *,
    full_table: bool = False,
) -> dict[str, Any]:
    schema_name, bare_table = table_name.split(".", 1)
    column_types = [
        (str(row[0]), str(row[1]).upper())
        for row in conn.execute(
            """
            SELECT column_name, data_type FROM information_schema.columns
            WHERE table_schema = ? AND table_name = ?
            ORDER BY ordinal_position
            """,
            [schema_name, bare_table],
        ).fetchall()
        if str(row[0]) not in {"created_at", "started_at", "ts", "updated_at"}
        and not (table_name == "sim.run_log" and str(row[0]) == "log_id")
    ]
    columns = [column for column, _data_type in column_types]
    quoted = []
    for column, data_type in column_types:
        identifier = f'"{column.replace(chr(34), chr(34) * 2)}"'
        value = f"json({identifier})" if data_type == "JSON" else identifier
        quoted.append(
            f"coalesce(cast({value} AS VARCHAR), '<NULL>')"
        )
    serialized = f"concat_ws(chr(31), {', '.join(quoted)})"
    has_sim_date = "sim_date" in columns
    date_bounded = has_sim_date and not full_table
    where = "WHERE sim_date BETWEEN ? AND ?" if date_bounded else ""
    params: list[Any] = [start_date, end_date] if date_bounded else []
    row = conn.execute(
        f"""
        SELECT count(*)::BIGINT,
               coalesce(sum(hash({serialized})::HUGEINT), 0)::VARCHAR
        FROM {table_name} {where}
        """,
        params,
    ).fetchone()
    return {
        "rows": int(row[0]),
        "hash_sum": str(row[1]),
        "columns": columns,
    }


def _bounded_checkpoint_replay(
    checkpoints: list[dict[str, Any]],
    start_date: date,
    end_date: date,
    artifact_dir: Path,
    *,
    settings: Settings | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Replay a completed non-decision day from a pre-Monday checkpoint."""
    candidates = []
    for item in checkpoints:
        checkpoint_date = item["sim_date"]
        replay_date = checkpoint_date - timedelta(days=1)
        if (
            checkpoint_date > start_date
            and start_date <= replay_date <= end_date
            and not is_agent_day(replay_date)
        ):
            candidates.append((checkpoint_date, replay_date, Path(item["path"])))
    if not candidates:
        evidence = {
            "status": "failed",
            "method": "checkpoint_non_decision_day_erp_replay",
            "reason": (
                "no pre-agent-day checkpoint contained a completed "
                "non-decision day inside the acceptance window"
            ),
        }
        return evidence, [
            "deterministic replay evidence has no eligible checkpoint boundary"
        ]

    checkpoint_date, replay_date, checkpoint_path = candidates[-1]
    artifact_dir.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        prefix=".acceptance-replay-",
        suffix=".duckdb",
        dir=artifact_dir,
        delete=False,
    )
    replay_path = Path(handle.name)
    handle.close()
    expected: dict[str, Any] = {}
    actual: dict[str, Any] = {}
    try:
        shutil.copyfile(checkpoint_path, replay_path)
        source = duckdb.connect(str(checkpoint_path), read_only=True)
        try:
            source_state = read_state(source)
            if source_state is None or source_state.sim_date != replay_date:
                raise RuntimeError(
                    f"checkpoint state is "
                    f"{source_state.sim_date if source_state else None}, "
                    f"expected {replay_date}"
                )
            expected = {
                table: _table_fingerprint(
                    source,
                    table,
                    replay_date,
                    replay_date,
                    full_table=True,
                )
                for table in FINGERPRINT_TABLES
            }
        finally:
            source.close()

        replay = duckdb.connect(str(replay_path))
        try:
            write_state(replay, sim_date=replay_date - timedelta(days=1))
            result = run_tick(
                replay,
                1,
                settings=settings,
                run_sanity=False,
                echo_sanity=False,
            )
            if result.end_date != replay_date:
                raise RuntimeError(
                    f"replay completed through {result.end_date}, "
                    f"expected {replay_date}"
                )
            procure_to_pay_integrity.assert_consistent(replay)
            assert_o2c_consistent(replay)
            financing.assert_day_commit_consistent(replay, replay_date)
            catalog.assert_consistent(replay)
            headcount.assert_consistent(replay)
            supplier_quote_integrity.assert_day_commit_consistent(
                replay,
                replay_date,
            )
            actual = {
                table: _table_fingerprint(
                    replay,
                    table,
                    replay_date,
                    replay_date,
                    full_table=True,
                )
                for table in FINGERPRINT_TABLES
            }
        finally:
            replay.close()

        mismatches = [
            table
            for table in FINGERPRINT_TABLES
            if expected[table] != actual[table]
        ]
        evidence = {
            "status": "passed" if not mismatches else "failed",
            "method": "checkpoint_non_decision_day_erp_replay",
            "checkpoint_date": checkpoint_date,
            "replayed_date": replay_date,
            "agent_execution": (
                "not_scheduled_for_selected_day; main acceptance remained "
                "live-agent enabled"
            ),
            "state_basis": (
                "persisted live-agent decisions, lifecycle outcomes, and ERP "
                "state present in the pre-Monday checkpoint"
            ),
            "fingerprint_scope": (
                "complete contents of every dated engine-output table, exact "
                "replay snapshot, in-place mutable parent, and simulation state"
            ),
            "integrity_checks": [
                "procure_to_pay_integrity.assert_consistent",
                "order_to_cash_integrity.assert_consistent",
                "financing.assert_day_commit_consistent",
                "catalog.assert_consistent",
                "headcount.assert_consistent",
                "supplier_quote_integrity.assert_day_commit_consistent",
            ],
            "expected_table_fingerprints": expected,
            "replayed_table_fingerprints": actual,
            "mismatched_tables": mismatches,
        }
        failures = (
            [
                "deterministic checkpoint replay fingerprint mismatch: "
                + ", ".join(mismatches)
            ]
            if mismatches
            else []
        )
        return evidence, failures
    except Exception as exc:
        evidence = {
            "status": "failed",
            "method": "checkpoint_non_decision_day_erp_replay",
            "checkpoint_date": checkpoint_date,
            "replayed_date": replay_date,
            "error": f"{type(exc).__name__}: {exc}",
            "expected_table_fingerprints": expected,
            "replayed_table_fingerprints": actual,
        }
        return evidence, [
            f"deterministic checkpoint replay failed: {type(exc).__name__}: {exc}"
        ]
    finally:
        replay_path.unlink(missing_ok=True)
        Path(f"{replay_path}.wal").unlink(missing_ok=True)


def _write_determinism_evidence(
    conn,
    path: Path,
    checkpoint_root: Path,
    start_date: date,
    end_date: date,
    *,
    settings: Settings | None = None,
) -> tuple[dict[str, Any], list[str]]:
    state = read_state(conn)
    assert state is not None
    expected_dates: list[date] = []
    current = start_date
    while current <= end_date:
        if current.weekday() == 0 or (
            current.day == 1 and current.month in {1, 4, 7, 10}
        ):
            expected_dates.append(current)
        current += timedelta(days=1)
    run_root = checkpoint_root / state.run_id
    checkpoints = []
    missing = []
    for sim_date in expected_dates:
        checkpoint = run_root / f"{sim_date}.duckdb"
        if checkpoint.exists():
            checkpoints.append(
                {
                    "sim_date": sim_date,
                    "path": str(checkpoint),
                    "bytes": checkpoint.stat().st_size,
                }
            )
        else:
            missing.append(sim_date.isoformat())
    runtime_replay, replay_failures = _bounded_checkpoint_replay(
        checkpoints,
        start_date,
        end_date,
        path.parent,
        settings=settings,
    )
    evidence = {
        "version": 2,
        "run_id": state.run_id,
        "seed": state.seed,
        "window": {"start": start_date, "end": end_date},
        "source_sha256": _source_fingerprint(),
        "expected_checkpoint_dates": expected_dates,
        "checkpoints": checkpoints,
        "missing_checkpoints": missing,
        "canonical_table_fingerprints": {
            table: _table_fingerprint(conn, table, start_date, end_date)
            for table in FINGERPRINT_TABLES
        },
        "runtime_replay": runtime_replay,
    }
    path.write_text(
        json.dumps(
            evidence,
            indent=2,
            sort_keys=True,
            default=_json_default,
        )
        + "\n",
        encoding="utf-8",
    )
    failures = [
        f"checkpoint evidence missing scheduled pre-day snapshot {sim_date}"
        for sim_date in missing
    ]
    failures.extend(replay_failures)
    return evidence, failures
