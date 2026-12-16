"""Typed Finance rulings for headcount requisitions.

The requisition row is the operational document; ``workflow.events`` is its
immutable decision trail.  Finance may transition only a pending requisition,
and every rejected command is recorded with an exact reason instead of
silently updating zero rows.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from hashlib import sha256
from typing import Literal

import duckdb

from agentic_company.erp import audit

WORKFLOW = "hire_to_retire"
EVENT_TYPE = "headcount_requisition_ruling"
REQUEST_EVENT_TYPE = "headcount_requisition_requested"


class ReasonCode(StrEnum):
    APPLIED = "applied"
    DENIED_BY_FINANCE = "denied_by_finance"
    INSUFFICIENT_AUTHORITY = "insufficient_authority"
    INVALID_REQUEST = "invalid_request"
    UNKNOWN_DEPARTMENT = "unknown_department"
    UNKNOWN_REQUISITION = "unknown_requisition"
    REQUISITION_ID_CONFLICT = "requisition_id_conflict"
    ILLEGAL_STATE = "illegal_state"


@dataclass(frozen=True)
class RequestHeadcountRequisition:
    command_id: str
    sim_date: date
    request_id: str
    department_id: str
    role_title: str
    salary: float
    justification: str
    actor_id: str
    decision_id: str


@dataclass(frozen=True)
class RuleHeadcountRequisition:
    command_id: str
    sim_date: date
    request_id: str
    ruling: Literal["approved", "denied"]
    actor_id: str
    decision_id: str
    expected_start_date: date | None = None
    denial_reason: str | None = None


@dataclass(frozen=True)
class CommandResult:
    document_id: str
    outcome: Literal["accepted", "rejected"]
    reason_code: ReasonCode
    changed: bool
    from_status: str | None
    to_status: str | None


def _event_id(
    command: RequestHeadcountRequisition | RuleHeadcountRequisition,
) -> str:
    return f"EVT-HR-{command.command_id}"


def _fingerprint(value: object) -> str:
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return sha256(encoded.encode("utf-8")).hexdigest()


def _request_payload(command: RequestHeadcountRequisition) -> dict[str, object]:
    salary = float(command.salary)
    return {
        "command_id": command.command_id,
        "sim_date": command.sim_date.isoformat(),
        "request_id": command.request_id,
        "department_id": command.department_id,
        "role_title": command.role_title,
        "salary": salary if math.isfinite(salary) else str(salary),
        "justification": command.justification,
        "actor_id": command.actor_id,
        "decision_id": command.decision_id,
    }


def _request_replay_result(
    conn: duckdb.DuckDBPyConnection,
    command: RequestHeadcountRequisition,
) -> CommandResult | None:
    row = conn.execute(
        """
        SELECT sim_date, workflow, event_type, actor_id, document_type,
               document_id, outcome, reason_code, from_status, to_status,
               correlation_id, causation_type, causation_id, detail
        FROM workflow.events
        WHERE event_id = ?
        """,
        [_event_id(command)],
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[13]) if isinstance(row[13], str) else (row[13] or {})
    expected = {
        "sim_date": command.sim_date,
        "workflow": WORKFLOW,
        "event_type": REQUEST_EVENT_TYPE,
        "actor_id": command.actor_id,
        "document_type": "headcount_requisition",
        "document_id": command.request_id,
        "correlation_id": command.decision_id,
        "causation_type": "agent_decision",
        "causation_id": command.decision_id,
        "command_fingerprint": _fingerprint(_request_payload(command)),
    }
    actual = {
        "sim_date": row[0],
        "workflow": row[1],
        "event_type": row[2],
        "actor_id": row[3],
        "document_type": row[4],
        "document_id": row[5],
        "correlation_id": row[10],
        "causation_type": row[11],
        "causation_id": row[12],
        "command_fingerprint": detail.get("command_fingerprint"),
    }
    if actual != expected:
        raise ValueError(
            "headcount request command ID collision with different payload: "
            f"{command.command_id}"
        )
    return CommandResult(
        document_id=str(row[5]),
        outcome=str(row[6]),
        reason_code=ReasonCode(str(row[7])),
        changed=False,
        from_status=row[8],
        to_status=row[9],
    )


def request_requisition(
    conn: duckdb.DuckDBPyConnection,
    command: RequestHeadcountRequisition,
) -> CommandResult:
    """Create or reject one exact CEO headcount request."""
    replay = _request_replay_result(conn, command)
    if replay is not None:
        return replay

    existing = conn.execute(
        "SELECT status FROM hr.requisitions WHERE req_id = ?",
        [command.request_id],
    ).fetchone()
    department_exists = bool(
        command.department_id
        and conn.execute(
            "SELECT 1 FROM hr.departments WHERE department_id = ?",
            [command.department_id],
        ).fetchone()
    )
    valid = (
        bool(command.command_id.strip())
        and bool(command.request_id.strip())
        and bool(command.role_title.strip())
        and bool(command.justification.strip())
        and math.isfinite(float(command.salary))
        and float(command.salary) > 0
    )
    if command.actor_id != "ceo":
        outcome = "rejected"
        reason = ReasonCode.INSUFFICIENT_AUTHORITY
        to_status = str(existing[0]) if existing else "rejected"
    elif not department_exists:
        outcome = "rejected"
        reason = ReasonCode.UNKNOWN_DEPARTMENT
        to_status = "rejected"
    elif not valid:
        outcome = "rejected"
        reason = ReasonCode.INVALID_REQUEST
        to_status = str(existing[0]) if existing else "rejected"
    elif existing is not None:
        outcome = "rejected"
        reason = ReasonCode.REQUISITION_ID_CONFLICT
        to_status = str(existing[0])
    else:
        outcome = "accepted"
        reason = ReasonCode.APPLIED
        to_status = "pending"
        conn.execute(
            """
            INSERT INTO hr.requisitions
                (req_id, sim_date, department_id, role_title, requested_date,
                 requested_by, salary, justification, status, approved_date,
                 approved_by, denied_reason, expected_start_date,
                 actual_start_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending',
                    NULL, NULL, NULL, NULL, NULL)
            """,
            [
                command.request_id,
                command.sim_date,
                command.department_id,
                command.role_title,
                command.sim_date,
                command.actor_id,
                round(float(command.salary), 2),
                command.justification,
            ],
        )

    audit.record_event(
        conn,
        event_id=_event_id(command),
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=REQUEST_EVENT_TYPE,
        actor_type="agent",
        actor_id=command.actor_id,
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.decision_id,
        document_type="headcount_requisition",
        document_id=command.request_id,
        from_status=None,
        to_status=to_status,
        outcome=outcome,
        reason_code=reason.value,
        detail={
            "command_fingerprint": _fingerprint(_request_payload(command)),
            "department_id": command.department_id,
            "role_title": command.role_title,
            "salary": round(float(command.salary), 2)
            if math.isfinite(float(command.salary))
            else None,
        },
    )
    return CommandResult(
        document_id=command.request_id,
        outcome=outcome,
        reason_code=reason,
        changed=outcome == "accepted",
        from_status=None,
        to_status=to_status,
    )


def _replay_result(
    conn: duckdb.DuckDBPyConnection,
    command: RuleHeadcountRequisition,
) -> CommandResult | None:
    row = conn.execute(
        """
        SELECT sim_date, workflow, event_type, actor_id, document_type,
               document_id, outcome, reason_code, from_status, to_status,
               correlation_id, causation_type, causation_id, detail
        FROM workflow.events
        WHERE event_id = ?
        """,
        [_event_id(command)],
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[13]) if isinstance(row[13], str) else (row[13] or {})
    expected_start_date = (
        command.expected_start_date.isoformat()
        if command.ruling == "approved" and command.expected_start_date
        else None
    )
    denial_reason = (
        (command.denial_reason or "Denied by Finance.")[:240]
        if command.ruling == "denied"
        else None
    )
    expected = {
        "sim_date": command.sim_date,
        "workflow": WORKFLOW,
        "event_type": EVENT_TYPE,
        "actor_id": command.actor_id,
        "document_type": "headcount_requisition",
        "document_id": command.request_id,
        "correlation_id": command.decision_id,
        "causation_type": "agent_decision",
        "causation_id": command.decision_id,
        "ruling": command.ruling,
        "expected_start_date": expected_start_date,
        "denial_reason": denial_reason,
    }
    actual = {
        "sim_date": row[0],
        "workflow": row[1],
        "event_type": row[2],
        "actor_id": row[3],
        "document_type": row[4],
        "document_id": row[5],
        "correlation_id": row[10],
        "causation_type": row[11],
        "causation_id": row[12],
        "ruling": detail.get("ruling"),
        "expected_start_date": detail.get("expected_start_date"),
        "denial_reason": detail.get("denial_reason"),
    }
    if actual != expected:
        raise ValueError(
            "headcount ruling command ID collision with different payload: "
            f"{command.command_id}"
        )
    return CommandResult(
        document_id=str(row[5]),
        outcome=str(row[6]),
        reason_code=ReasonCode(str(row[7])),
        changed=False,
        from_status=row[8],
        to_status=row[9],
    )


def rule_requisition(
    conn: duckdb.DuckDBPyConnection,
    command: RuleHeadcountRequisition,
) -> CommandResult:
    """Apply or reject one exact Finance requisition ruling."""
    replay = _replay_result(conn, command)
    if replay is not None:
        return replay

    row = conn.execute(
        """
        SELECT status, approved_date, approved_by, denied_reason,
               expected_start_date
        FROM hr.requisitions WHERE req_id = ?
        """,
        [command.request_id],
    ).fetchone()
    from_status = str(row[0]) if row else None
    if command.actor_id != "finance":
        outcome = "rejected"
        reason = ReasonCode.INSUFFICIENT_AUTHORITY
        to_status = from_status
    elif row is None:
        outcome = "rejected"
        reason = ReasonCode.UNKNOWN_REQUISITION
        to_status = None
    elif from_status != "pending":
        outcome = "rejected"
        reason = ReasonCode.ILLEGAL_STATE
        to_status = from_status
    else:
        outcome = "accepted"
        reason = (
            ReasonCode.APPLIED
            if command.ruling == "approved"
            else ReasonCode.DENIED_BY_FINANCE
        )
        to_status = command.ruling

    detail = {
        "ruling": command.ruling,
        "previous_status": from_status,
        "previous_approved_date": row[1] if row else None,
        "previous_approved_by": row[2] if row else None,
        "previous_denied_reason": row[3] if row else None,
        "previous_expected_start_date": row[4] if row else None,
        "expected_start_date": (
            command.expected_start_date
            if command.ruling == "approved"
            else None
        ),
        "denial_reason": (
            (command.denial_reason or "Denied by Finance.")[:240]
            if command.ruling == "denied"
            else None
        ),
    }
    if outcome == "accepted":
        if command.ruling == "approved":
            if command.expected_start_date is None:
                raise ValueError(
                    "approved headcount ruling requires expected_start_date"
                )
            conn.execute(
                """
                UPDATE hr.requisitions
                SET status = 'approved', approved_date = ?, approved_by = ?,
                    denied_reason = NULL, expected_start_date = ?
                WHERE req_id = ? AND status = 'pending'
                """,
                [
                    command.sim_date,
                    command.actor_id,
                    command.expected_start_date,
                    command.request_id,
                ],
            )
        else:
            conn.execute(
                """
                UPDATE hr.requisitions
                SET status = 'denied', approved_date = NULL, approved_by = NULL,
                    denied_reason = ?, expected_start_date = NULL
                WHERE req_id = ? AND status = 'pending'
                """,
                [
                    (command.denial_reason or "Denied by Finance.")[:240],
                    command.request_id,
                ],
            )

    audit.record_event(
        conn,
        event_id=_event_id(command),
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=EVENT_TYPE,
        actor_type="agent",
        actor_id=command.actor_id,
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.decision_id,
        document_type="headcount_requisition",
        document_id=command.request_id,
        from_status=from_status,
        to_status=to_status,
        outcome=outcome,
        reason_code=reason.value,
        detail=detail,
    )
    return CommandResult(
        document_id=command.request_id,
        outcome=outcome,
        reason_code=reason,
        changed=outcome == "accepted",
        from_status=from_status,
        to_status=to_status,
    )


def rewind_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    """Restore requisitions changed by accepted rulings before replay deletion."""
    rows = conn.execute(
        """
        SELECT document_id, detail
        FROM workflow.events
        WHERE sim_date = ? AND workflow = ? AND event_type = ?
          AND outcome = 'accepted'
        ORDER BY event_id
        """,
        [sim_date, WORKFLOW, EVENT_TYPE],
    ).fetchall()
    for request_id, raw_detail in rows:
        detail = (
            json.loads(raw_detail)
            if isinstance(raw_detail, str)
            else (raw_detail or {})
        )
        conn.execute(
            """
            UPDATE hr.requisitions
            SET status = ?, approved_date = ?, approved_by = ?,
                denied_reason = ?, expected_start_date = ?
            WHERE req_id = ?
            """,
            [
                detail.get("previous_status"),
                detail.get("previous_approved_date"),
                detail.get("previous_approved_by"),
                detail.get("previous_denied_reason"),
                detail.get("previous_expected_start_date"),
                request_id,
            ],
        )


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Reject accepted rulings whose operational document did not transition."""
    _assert_consistent_where(conn, "e.sim_date = ?", [sim_date])


def assert_consistent(conn: duckdb.DuckDBPyConnection) -> None:
    """Audit all request and ruling outcomes against requisition state."""
    _assert_consistent_where(conn, "true", [])


def _assert_consistent_where(
    conn: duckdb.DuckDBPyConnection,
    where: str,
    params: list[object],
) -> None:
    bad_rulings = conn.execute(
        f"""
        SELECT e.event_id
        FROM workflow.events e
        LEFT JOIN hr.requisitions r ON r.req_id = e.document_id
        WHERE {where} AND e.workflow = ? AND e.event_type = ?
          AND (
              (e.outcome = 'accepted' AND (
                  r.req_id IS NULL
                  OR (
                      e.to_status = 'approved'
                      AND r.status NOT IN ('approved', 'filled')
                  )
                  OR (
                      e.to_status = 'denied'
                      AND r.status <> 'denied'
                  )
              ))
              OR (e.outcome = 'rejected' AND e.reason_code NOT IN (
                  'insufficient_authority', 'unknown_requisition',
                  'illegal_state'
              ))
          )
        ORDER BY e.event_id
        """,
        [*params, WORKFLOW, EVENT_TYPE],
    ).fetchall()
    bad_requests = conn.execute(
        f"""
        SELECT e.event_id
        FROM workflow.events e
        LEFT JOIN hr.requisitions r ON r.req_id = e.document_id
        WHERE {where} AND e.workflow = ? AND e.event_type = ?
          AND (
              (e.outcome = 'accepted' AND (
                  r.req_id IS NULL
                  OR r.requested_by <> e.actor_id
                  OR r.sim_date <> e.sim_date
              ))
              OR (e.outcome = 'rejected' AND e.reason_code NOT IN (
                  'insufficient_authority', 'invalid_request',
                  'unknown_department', 'requisition_id_conflict'
              ))
          )
        ORDER BY e.event_id
        """,
        [*params, WORKFLOW, REQUEST_EVENT_TYPE],
    ).fetchall()
    bad = [*bad_rulings, *bad_requests]
    if bad:
        raise RuntimeError(
            "headcount requisition lifecycle is inconsistent: "
            + ", ".join(str(row[0]) for row in bad[:10])
        )


__all__ = [
    "CommandResult",
    "EVENT_TYPE",
    "ReasonCode",
    "REQUEST_EVENT_TYPE",
    "RequestHeadcountRequisition",
    "RuleHeadcountRequisition",
    "WORKFLOW",
    "assert_consistent",
    "assert_day_commit_consistent",
    "rewind_day",
    "request_requisition",
    "rule_requisition",
]
