"""Validate that agent prose promises only typed, executable actions."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

import duckdb

from agentic_company.action_surface_models import MemoMismatch, _rows, _safe_json
from agentic_company.agents.decision_contract import _claimed_shift_counts


_PROMISES: tuple[tuple[str, str, str], ...] = (
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|executing|initiating|"
        r"implementing|propos(?:e|ed|ing)|request(?:ed|ing)?)\b"
        r".{0,100}?\b(?:reduce headcount|headcount reduction|layoffs?|rif)\b",
        "headcount reduction",
        "headcount_reductions",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|executing|initiating|"
        r"implementing|propos(?:e|ed|ing)|request(?:ed|ing)?)\b"
        r".{0,100}?\b(?:renegotiat(?:e|ing)|resiz(?:e|ing))\b"
        r".{0,50}?\b(?:commitment|promise|volume)\b",
        "commitment renegotiation",
        "commitment_renegotiations",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|approv(?:e|ed|ing)|"
        r"authoriz(?:e|ed|ing)|open(?:ed|ing)?|request(?:ed|ing)?)\b"
        r".{0,100}?\b(?:hir(?:e|es|ed|ing)|headcounts?|requisitions?|"
        r"(?:new|unfilled|staff(?:ing)?|job)\s+positions?|"
        r"(?:manager|director|executive|lead)\s+roles?|"
        r"add(?:ed|ing)?\s+(?:(?:a|an|another|one|two|three|\d+)\s+)?"
        r"(?:heads?|employees?|staff))\b",
        "headcount request",
        "headcount_requests",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|approved|executing|initiating|"
        r"implementing|propos(?:e|ed|ing)|escalat(?:e|ing) for|"
        r"request(?:ed|ing)?)\b.{0,100}?\b(?:3pl|overflow|expand(?:ing)? "
        r"(?:the )?(?:warehouse|capacity))\b",
        "facility capacity action",
        "facility_action",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am|have)|executing|initiating|"
        r"implementing|propos(?:e|ed|ing))\b.{0,100}?\b"
        r"(?:liquidat(?:e|ing)|inventory markdown)\b",
        "inventory liquidation",
        "liquidation_proposals",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am|have)|executing|initiating|"
        r"implementing|propos(?:e|ed|ing))\b.{0,100}?\bcancel(?:ling)?\b"
        r".{0,40}?\b(?:po|purchase order|inbound)\b",
        "purchase-order cancellation",
        "cancel_purchase_order_ids",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am|have)|executing|initiating|"
        r"implementing)\b.{0,100}?\b(?:expedit(?:e|ing)|air freight)\b",
        "expedite",
        "purchase_orders.freight=air|expedite_purchase_order_ids",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am|have)|executing|initiating|"
        r"implementing|propos(?:e|ed|ing))\b.{0,100}?\bdiscontinu(?:e|ing)\b",
        "SKU discontinuation",
        "discontinuations",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|request(?:ed|ing)?)\b"
        r".{0,80}?\b(?:loan|term facility|refinanc)\b",
        "financing request",
        "loan_request",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|approved|reject(?:ed|ing))\b"
        r".{0,80}?\blaunch\b",
        "launch ruling",
        "launch_approvals|launch_rejections",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|implementing|initiating)\b"
        r".{0,80}?\b(?:promo(?:tion)?|discount|markdown)\b",
        "promotion",
        "promos",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|initiating|pursu(?:e|ing)|"
        r"pitch(?:ing)?)\b.{0,100}?\b(?:new account|prospect)\b",
        "account pursuit",
        "account_pursuits",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|propos(?:e|ed|ing))\b"
        r".{0,100}?\bnew\b.{0,40}?\bplatform\b",
        "new-platform proposal or ruling",
        "platform_proposals|new_products|launch_approvals|capex_authorizations",
    ),
    (
        r"\b(?:we (?:will|are)|i (?:will|am)|executing|initiating)\b"
        r".{0,80}?\bdisput(?:e|ing)\b.{0,40}?\bchargeback",
        "chargeback dispute",
        "UNAVAILABLE",
    ),
)
_NONCOMMITTAL_PROMISE = re.compile(
    r"\b(?:defer(?:s|red|ring)?|declin(?:e|es|ed|ing)|not|without|"
    r"hold(?:s|ing)?|rather\s+than|over\s+(?:paying|approving|authorizing)|"
    r"no\s+(?:new\s+)?)\b",
    re.IGNORECASE,
)
_PROMISE_CLAUSE_BOUNDARY = re.compile(
    r"(?:[.!?;\n]+|,\s*(?:and|but|yet)\s+|\b(?:but|however)\b)",
    re.IGNORECASE,
)
_LIQUIDATION_DISCOUNT = re.compile(
    r"\b(?:liquidat\w*|inventory\s+(?:clearance|markdown)|"
    r"dead[- ]stock|clear(?:ing)?\s+(?:the\s+)?excess)\b",
    re.IGNORECASE,
)
_PURCHASE_RULING_DENIAL = re.compile(
    r"\b(?:den(?:y|ies|ied|ying|ial)|reject(?:s|ed|ing|ion)?)\b",
    re.IGNORECASE,
)
_PURCHASE_REQUEST_ID = re.compile(r"\bPOR-[A-Za-z0-9-]+\b", re.IGNORECASE)


def _promise_is_noncommittal(text: str, match: re.Match[str]) -> bool:
    """Scope a qualifier to the clause containing one concrete promise."""
    clause_start = 0
    for boundary in _PROMISE_CLAUSE_BOUNDARY.finditer(
        text, 0, match.start()
    ):
        clause_start = boundary.end()
    return bool(
        _NONCOMMITTAL_PROMISE.search(text[clause_start : match.end()])
    )


def _promise_clause(text: str, match: re.Match[str]) -> str:
    clause_start = 0
    for boundary in _PROMISE_CLAUSE_BOUNDARY.finditer(
        text, 0, match.start()
    ):
        clause_start = boundary.end()
    boundary = _PROMISE_CLAUSE_BOUNDARY.search(text, match.end())
    clause_end = boundary.start() if boundary else len(text)
    return text[clause_start:clause_end]


def _promise_contract_is_available(
    *,
    role: str,
    action: str,
    default_required: str,
    payload: dict[str, Any],
    text: str,
    match: re.Match[str],
) -> tuple[str, bool]:
    """Resolve role-specific typed authority for one matched action clause."""
    required = default_required
    if action == "expedite":
        if role == "finance":
            clause = _promise_clause(text, match)
            is_denial = bool(_PURCHASE_RULING_DENIAL.search(clause))
            required = "denied_po_ids" if is_denial else "approved_po_ids"
            claimed = {
                value.upper()
                for value in _PURCHASE_REQUEST_ID.findall(clause)
            }
            typed = {
                str(value).upper()
                for value in (payload.get(required) or [])
            }
            return required, bool(claimed) and claimed <= typed
        if role != "supply_chain":
            return "UNAVAILABLE", False
        # A new buy is expedited by its own freight mode; pre-migration
        # payloads carried the same intent in expedite_skus.
        air_freight = any(
            str(item.get("freight") or "") == "air"
            for item in (payload.get("purchase_orders") or [])
        )
        if air_freight or payload.get("expedite_skus"):
            return required, True
    available = any(
        (value := payload.get(field_name)) is not None
        and value != []
        and value != {}
        and value != "none"
        for field_name in required.split("|")
    )
    return required, available


def find_memo_mismatches(
    conn: duckdb.DuckDBPyConnection, start_date: date, end_date: date
) -> list[MemoMismatch]:
    mismatches: list[MemoMismatch] = []
    for row in _rows(
        conn,
        """
        SELECT decision_id, sim_date, agent_role, payload, rationale, memo_summary
        FROM ground_truth.decisions WHERE sim_date BETWEEN ? AND ?
        """,
        [start_date, end_date],
    ):
        payload = _safe_json(row["payload"])
        prose = (
            f"{str(row['rationale'] or '')}\n"
            f"{str(row['memo_summary'] or '')}"
        )
        lower = prose.casefold()
        for pattern, action, required in _PROMISES:
            for match in re.finditer(pattern, lower, re.DOTALL):
                if _promise_is_noncommittal(lower, match):
                    continue
                effective_required, available = (
                    _promise_contract_is_available(
                        role=str(row["agent_role"]),
                        action=action,
                        default_required=required,
                        payload=payload,
                        text=lower,
                        match=match,
                    )
                )
                if effective_required != "UNAVAILABLE" and available:
                    continue
                if (
                    action == "promotion"
                    and payload.get("liquidation_proposals")
                    and _LIQUIDATION_DISCOUNT.search(match.group(0))
                ):
                    continue
                mismatches.append(
                    MemoMismatch(
                        sim_date=row["sim_date"],
                        role=str(row["agent_role"]),
                        decision_id=str(row["decision_id"]),
                        promised_action=action,
                        required_field=effective_required,
                        excerpt=prose[
                            max(0, match.start() - 40) : match.end() + 80
                        ],
                    )
                )
                break
        cadence_matches = re.findall(
            r"(?:email(?:\s+cadence)?[^\n.]{0,35}?\b(\d+)\s*x"
            r"|\b(\d+)\s*x[^\n.]{0,35}?email)",
            prose,
            re.IGNORECASE,
        )
        claimed_cadences = {
            int(left or right)
            for left, right in cadence_matches
            if left or right
        }
        actual_cadence = payload.get("email_sends_per_week")
        if claimed_cadences and claimed_cadences != {actual_cadence}:
            mismatches.append(
                MemoMismatch(
                    sim_date=row["sim_date"],
                    role=str(row["agent_role"]),
                    decision_id=str(row["decision_id"]),
                    promised_action="email cadence",
                    required_field="email_sends_per_week matching prose",
                    excerpt=str(row["memo_summary"] or ""),
                )
            )
        # Reuse decision_contract's shift-commitment extraction so the gate's
        # notion of a genuine claim matches generation time exactly: same
        # hedge/history/present-narration filters, and the same rule that an
        # unset `shifts` (a derived schedule) never satisfies a committed
        # count, since {None} can never equal a nonempty set of ints.
        claimed_shifts = _claimed_shift_counts(prose)
        shift_counts = {count for count, _ in claimed_shifts}
        actual_shifts = payload.get("shifts")
        if shift_counts and shift_counts != {actual_shifts}:
            mismatches.append(
                MemoMismatch(
                    sim_date=row["sim_date"],
                    role=str(row["agent_role"]),
                    decision_id=str(row["decision_id"]),
                    promised_action="shift schedule",
                    required_field="shifts matching prose",
                    excerpt=str(row["memo_summary"] or ""),
                )
            )

    board_action = re.compile(
        r"\b(?:we|i)\s+(?:are|am|will)\s+.{0,100}\b"
        r"(?:greenlight(?:ing)?|approv(?:e|ing)|execut(?:e|ing)|"
        r"initiat(?:e|ing)|liquidat(?:e|ing)|launch(?:ing)?|"
        r"(?:tooling|capex) investment|3pl|warehouse expansion|"
        r"hire|refinanc(?:e|ing)|purchase order)\b",
        re.IGNORECASE | re.DOTALL,
    )
    for row in _rows(
        conn,
        """
        SELECT minutes_id, sim_date, body FROM comms.board_minutes
        WHERE sim_date BETWEEN ? AND ?
        """,
        [start_date, end_date],
    ):
        match = board_action.search(str(row["body"] or ""))
        if match:
            mismatches.append(
                MemoMismatch(
                    sim_date=row["sim_date"],
                    role="ceo",
                    decision_id=str(row["minutes_id"]),
                    promised_action=(
                        "operating action in communication-only board memo"
                    ),
                    required_field="typed department decision",
                    excerpt=str(row["body"])[
                        max(0, match.start() - 40) : match.end() + 80
                    ],
                )
            )

    unrepresentable_term = re.compile(
        r"\b(?:buy[- ]?back|repurchas\w*|"
        r"volume[- ]?(?:based\s+)?rebate|"
        r"rebate[^\n.]{0,50}(?:units|volume threshold|exceed))\b",
        re.IGNORECASE,
    )
    for row in _rows(
        conn,
        """
        SELECT transcript_id, sim_date, message
        FROM comms.negotiation_transcripts
        WHERE sim_date BETWEEN ? AND ? AND negotiation_type = 'line_review'
        """,
        [start_date, end_date],
    ):
        match = unrepresentable_term.search(str(row["message"] or ""))
        if match:
            mismatches.append(
                MemoMismatch(
                    sim_date=row["sim_date"],
                    role="sales_or_market",
                    decision_id=str(row["transcript_id"]),
                    promised_action="unrepresentable line-review term",
                    required_field="LineReviewOutcome executable term",
                    excerpt=str(row["message"])[
                        max(0, match.start() - 40) : match.end() + 80
                    ],
                )
            )
    return mismatches
