"""Canonical persistence for accepted department decisions and public memos."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import duckdb
from pydantic import BaseModel

from agentic_company.agents.decision_contract import _Decision
from agentic_company.engine.simtime import fiscal_quarter
from agentic_company.state import append_run_log

DECISION_TYPE = {
    "ceo": "ceo_decision",
    "sales": "sales_plan",
    "product": "product_plan",
    "marketing": "marketing_plan",
    "supply_chain": "supply_plan",
    "warehouse": "warehouse_plan",
    "finance": "finance_plan",
}

# Finance decides twice a week and the two passes own different fields, so they
# are different decision types: a latest-wins reader of the standing envelopes
# would otherwise land on the ruling row, which never carries them.
#
# The ruling pass keeps the historical ``finance_plan`` name. Ruling fields are
# read by the release gate (`erp.procure_to_pay_release_policy.matching_override`
# looks up an `ExposureOverride` there), and by every checkpoint written before
# the cadence split, where one row carried both passes' fields.
FINANCE_POLICY_DECISION_TYPE = "finance_policy_plan"

# Sales and Product each decide on two cadences with different contracts: a
# monthly plan and a small weekly exception turn. Same reasoning as Finance —
# a latest-wins reader of the monthly channel or launch plan must never land on
# the weekly exception payload, which carries none of those fields.
SALES_WEEKLY_DECISION_TYPE = "sales_weekly_plan"
PRODUCT_WEEKLY_DECISION_TYPE = "product_weekly_plan"

DECISION_TYPE_BY_PASS = {
    ("finance", "policy"): FINANCE_POLICY_DECISION_TYPE,
    ("sales", "weekly"): SALES_WEEKLY_DECISION_TYPE,
    ("product", "weekly"): PRODUCT_WEEKLY_DECISION_TYPE,
}
# Newest first: a policy row for a date outranks a legacy one-pass row for it.
_FINANCE_POLICY_ORDER = (
    "ORDER BY sim_date DESC, "
    f"CASE decision_type WHEN '{FINANCE_POLICY_DECISION_TYPE}' THEN 0 "
    "ELSE 1 END, decision_id DESC"
)


def decision_type(role: str, suffix: str | None = None) -> str:
    return DECISION_TYPE_BY_PASS.get((role, suffix), DECISION_TYPE[role])


def finance_policy_decisions(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    exact: bool = False,
    since: date | None = None,
    limit: int = 12,
) -> list[tuple[str, dict[str, Any]]]:
    """Finance's standing-policy decisions as ``(id, payload)``, newest first.

    A legacy one-pass ``finance_plan`` row is still a policy row: it carried the
    envelopes before the cadence split, so replaying an old checkpoint has to
    find them there.

    ``since`` bounds the search below, for a caller asking what Finance has said
    inside a period rather than what it said most recently — the month's
    open-to-buy in :func:`agents.otb.envelope` is the case that needs it.
    """
    bounds: list[object] = [sim_date]
    lower = ""
    if since is not None:
        lower = "AND sim_date >= ? "
        bounds.append(since)
    rows = conn.execute(
        "SELECT decision_id, payload FROM ground_truth.decisions "
        f"WHERE decision_type IN ('{FINANCE_POLICY_DECISION_TYPE}', "
        f"'{DECISION_TYPE['finance']}') "
        f"AND sim_date {'=' if exact else '<='} ? "
        f"{lower}"
        f"{_FINANCE_POLICY_ORDER} LIMIT ?",
        [*bounds, limit],
    ).fetchall()
    decisions: list[tuple[str, dict[str, Any]]] = []
    for stored_id, payload_json in rows:
        try:
            payload = json.loads(payload_json) if payload_json else {}
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            decisions.append((str(stored_id), payload))
    return decisions


def finance_policy_payloads(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    exact: bool = False,
    since: date | None = None,
    limit: int = 12,
) -> list[dict[str, Any]]:
    return [
        payload
        for _decision_id, payload in finance_policy_decisions(
            conn, sim_date, exact=exact, since=since, limit=limit
        )
    ]


def decision_id(
    sim_date: date,
    role: str,
    suffix: str | None = None,
) -> str:
    base = f"DEC-{sim_date:%Y%m%d}-{role}"
    return f"{base}-{suffix}" if suffix else base


def record_prose_action_mismatches(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    role: str,
    decision: BaseModel,
    stored_decision_id: str,
) -> list[str]:
    """Log narration that claims an action the typed payload cannot execute.

    ``sim.run_log`` is used for the same reason `preflight.record_preflight`
    uses it: this is agent telemetry about a draft, not a business outcome that
    belongs in the published workflow ledger. Nothing here is an ERP write, so
    replaying a day re-derives it rather than needing reset coverage, and the
    post-hoc gate in `action_surface_memo_validation` keeps deriving its own
    findings from the persisted decision row independently of this log.
    """
    if not isinstance(decision, _Decision):
        return []
    return [
        append_run_log(
            conn,
            sim_date,
            "WARN",
            f"agents.prose_contract.{role}",
            mismatch.message,
            {
                "decision_id": stored_decision_id,
                "model": type(decision).__name__,
                **mismatch.as_dict(),
            },
        )
        for mismatch in decision.prose_action_mismatches()
    ]


def record_decision(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    role: str,
    decision: BaseModel,
    llm_call_id: str | None,
    *,
    decision_suffix: str | None = None,
    write_memo: bool = True,
) -> str:
    stored_decision_id = decision_id(sim_date, role, decision_suffix)
    payload = decision.model_dump(mode="json")
    rationale = str(payload.pop("rationale", ""))
    memo_summary = str(payload.pop("memo_summary", ""))
    conn.execute(
        "DELETE FROM ground_truth.decisions WHERE decision_id = ?",
        [stored_decision_id],
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary, llm_call_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            stored_decision_id,
            sim_date,
            role,
            decision_type(role, decision_suffix),
            json.dumps(payload, default=str),
            rationale,
            memo_summary,
            llm_call_id,
        ],
    )
    record_prose_action_mismatches(
        conn, sim_date, role, decision, stored_decision_id
    )
    if not write_memo:
        return stored_decision_id
    memo_id = f"MEMO-{sim_date:%Y%m%d}-{role}"
    conn.execute("DELETE FROM comms.memos WHERE memo_id = ?", [memo_id])
    conn.execute(
        "INSERT INTO comms.memos (memo_id, sim_date, author_role, audience, "
        "subject, body, decision_id) VALUES (?, ?, ?, 'all', ?, ?, ?)",
        [
            memo_id,
            sim_date,
            role,
            (
                f"{role.replace('_', ' ').title()} — "
                f"{fiscal_quarter(sim_date)} week of {sim_date}"
            ),
            memo_summary,
            stored_decision_id,
        ],
    )
    return stored_decision_id


__all__ = [
    "DECISION_TYPE",
    "FINANCE_POLICY_DECISION_TYPE",
    "PRODUCT_WEEKLY_DECISION_TYPE",
    "SALES_WEEKLY_DECISION_TYPE",
    "decision_id",
    "decision_type",
    "finance_policy_decisions",
    "finance_policy_payloads",
    "record_decision",
    "record_prose_action_mismatches",
]
