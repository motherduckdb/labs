"""Durable JSON-ledger and Markdown-report rendering for action-surface results."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

from agentic_company.action_surface_models import GateResult

def _json_default(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"cannot serialize {type(value).__name__}")


def write_artifacts(
    result: GateResult,
    artifact_dir: Path,
    *,
    overall_ok: bool | None = None,
    additional_failures: list[str] | None = None,
) -> tuple[Path, Path]:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = artifact_dir / "exception-action-outcome-ledger.json"
    report_path = artifact_dir / "action-surface-report.md"
    failures = [*result.failures, *(additional_failures or [])]
    accepted = result.ok if overall_ok is None else overall_ok
    ledger = {
        "version": 1,
        "start_date": result.start_date,
        "end_date": result.end_date,
        "ok": accepted,
        "gate_ok": result.ok,
        "failures": failures,
        "cadence_counts": result.cadence_counts,
        "model_stats": result.model_stats,
        "final_state": result.final_state,
        "explained_integrity_findings": result.explained_integrity_findings,
        "memo_mismatches": [asdict(item) for item in result.memo_mismatches],
        "exceptions": [asdict(item) for item in result.chains],
        "attempts": [asdict(item) for item in result.attempts],
    }
    ledger_path.write_text(
        json.dumps(ledger, indent=2, sort_keys=True, default=_json_default) + "\n",
        encoding="utf-8",
    )
    lines = [
        "# Live-agent action-surface acceptance report",
        "",
        f"- Window: {result.start_date} through {result.end_date}",
        f"- Gate: **{'PASS' if accepted else 'FAIL'}**",
        f"- Decision phases: {result.cadence_counts}",
        f"- Model calls/retries: {result.model_stats}",
        "",
        "## Model policy and calls",
        "",
        "| Role | Model | Reasoning | Calls | Failed round trips |",
        "|---|---|---|---:|---:|",
    ]
    lines.extend(
        f"| {item['role']} | `{item['model']}` | "
        f"{item['reasoning_effort']} | {item['calls']} | "
        f"{item['failed_round_trips']} |"
        for item in result.model_stats.get("by_role", [])
    )
    if not result.model_stats.get("by_role"):
        lines.append("| — | — | — | 0 | 0 |")
    lines.extend([
        "",
        "## Failures",
        "",
    ])
    lines.extend(f"- {failure}" for failure in failures)
    if not failures:
        lines.append("- None.")
    lines.extend(["", "## Exception chains", ""])
    for chain in result.chains:
        status = (
            "deadlocked"
            if chain.deadlocked
            else "invisible"
            if chain.invisible
            else "unexplained"
            if chain.unexplained
            else "resolved"
            if chain.resolved
            else "adapted/active"
        )
        lines.append(
            f"### {chain.exception_id} — {status}\n\n"
            f"{chain.owner_role} observed it on {len(chain.observations)} cadence(s), "
            f"from {chain.first_observed} through {chain.last_observed}; "
            f"{len(chain.attempts)} relevant attempt(s) are persisted."
            + (
                f" Terminal outcome: `{chain.terminal_outcome}`."
                if chain.terminal_outcome
                else ""
            )
        )
        for attempt in chain.attempts:
            feedback = attempt["feedback_visible"]
            persisted = attempt.get("outcome_ref") or "none"
            document = attempt.get("outcome_document_id") or "none"
            summary = " ".join(str(attempt.get("summary") or "").split())
            lines.append(
                f"- {attempt['sim_date']} `{attempt['role']}.{attempt['field']}` "
                f"[{attempt['kind']}]: {summary}; outcome="
                f"{attempt['outcome'] or 'not persisted'}"
                + (f" / {attempt['outcome_reason']}" if attempt["outcome_reason"] else "")
                + f"; outcome_ref=`{persisted}`; document=`{document}`"
                + (
                    f"; next-briefing feedback={feedback}"
                    if feedback is not None
                    else "; no proved next-briefing feedback"
                )
            )
    if not result.chains:
        lines.append("- No material exceptions were observed.")
    lines.extend(["", "## Action attempts", ""])
    for attempt in result.attempts:
        subjects = ", ".join(attempt.subjects) or "none"
        outcome = attempt.outcome or "not persisted"
        if attempt.outcome_reason:
            outcome = f"{outcome} / {attempt.outcome_reason}"
        feedback = (
            str(attempt.feedback_visible)
            if attempt.feedback_visible is not None
            else "not proved"
        )
        lines.append(
            f"- {attempt.sim_date} `{attempt.role}.{attempt.field}` "
            f"[{attempt.kind}]: subjects=`{subjects}`; outcome={outcome}; "
            f"outcome_ref=`{attempt.outcome_ref or 'none'}`; "
            f"next-briefing feedback={feedback}"
        )
    if not result.attempts:
        lines.append("- None.")
    lines.extend(["", "## Memo/action mismatches", ""])
    lines.extend(
        f"- {item.sim_date} {item.role}: {item.promised_action} requires `{item.required_field}` — {item.excerpt}"
        for item in result.memo_mismatches
    )
    if not result.memo_mismatches:
        lines.append("- None.")
    lines.extend(["", "## Integrity and final business state", ""])
    if result.integrity_findings:
        lines.extend(f"- {finding}" for finding in result.integrity_findings)
    else:
        lines.append(
            "- No unexplained sanity warnings or errors were recorded in "
            "the acceptance window."
        )
    if result.explained_integrity_findings:
        lines.extend(["", "### Explained acceptance-window sanity findings", ""])
        for finding in result.explained_integrity_findings:
            lines.append(
                f"- **{finding['status']}** — {finding['check']}: "
                f"{finding['message']} {finding['explanation']}"
            )
    lifecycle = result.final_state.get("product_lifecycle", {})
    lines.extend(
        [
            "",
            "### Supplier quote and tooling-capex lifecycle",
            "",
            "| Status | Quotes | Tooling exposure |",
            "|---|---:|---:|",
            f"| Pending / unresolved | {lifecycle.get('pending_supplier_quotes', 0)} | "
            f"${lifecycle.get('unresolved_supplier_quote_tooling_exposure', 0):,.2f} |",
            f"| Accepted / committed | {lifecycle.get('accepted_supplier_quotes', 0)} | "
            f"${lifecycle.get('accepted_supplier_quote_tooling_commitment', 0):,.2f} |",
            f"| Rejected / avoided | {lifecycle.get('rejected_supplier_quotes', 0)} | "
            f"${lifecycle.get('rejected_supplier_quote_tooling_exposure', 0):,.2f} |",
        ]
    )
    lines.append(f"- Final state: `{json.dumps(result.final_state, default=_json_default, sort_keys=True)}`")
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ledger_path, report_path
