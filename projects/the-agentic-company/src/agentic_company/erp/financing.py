"""ERP-owned financing-facility commitment lifecycle.

Agents and external counterparties can negotiate terms, but only this module
may turn those terms into a live facility. Commands are immutable, replay-safe,
and produce an exact reason-coded workflow outcome before daily financing
physics can fund the accepted document.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Literal

import duckdb

from agentic_company.erp import audit
from agentic_company.erp.liquidity import evaluate_liquidity_reservation

WORKFLOW = "finance_controls"
EVENT_TYPE = "loan_negotiation_ruling"
FacilityType = Literal[
    "term_loan",
    "bridge_loan",
    "equity",
    "forbearance",
]
_FACILITY_TYPES = frozenset(
    {"term_loan", "bridge_loan", "equity", "forbearance"}
)


# Facility types whose acceptance creates an undrawn commitment rather than a
# cash transfer. A term facility has an availability test and draw mechanics: the
# company signs, pays the closing fee, and borrows against it when it needs the
# money. The other types settle at signing — an equity subscription is wired by
# the investor, a rescue bridge is a single emergency advance, and a forbearance
# moves no cash at all — so they keep funding on their origination date.
COMMITMENT_FACILITY_TYPES = frozenset({"term_loan"})

# Facility types that repay principal on a schedule. A revolver is managed by
# `engine.finance._manage_revolver`, which sweeps it against the cash buffer
# rather than amortising it; equity is never repaid; forbearance carries no
# principal at all.
AMORTIZING_FACILITY_TYPES = frozenset({"term_loan", "bridge_loan"})

# The term to assume for a facility whose row states no maturity. Every facility
# this world writes has one, so this only covers hand-built or imported rows.
DEFAULT_AMORTIZATION_TERM_MONTHS = 48

PREPAYMENT_EVENT_TYPE = "debt_prepayment_authorization"

# Statuses that mean the facility is finished: nothing left to draw, nothing left
# to repay. An `expired` facility is deliberately absent — its availability has
# lapsed but any balance is still owed, and still prepayable.
_SETTLED_STATUSES = frozenset({"repaid", "closed", "cancelled"})
EQUITY_TTM_REVENUE_MULTIPLE = 2.0


class ReasonCode(StrEnum):
    APPLIED = "applied"
    LENDER_DECLINED = "lender_declined"
    CEO_APPROVAL_REQUIRED = "ceo_approval_required"
    CEO_DECLINED = "ceo_declined"
    CEO_TERMS_MISMATCH = "ceo_terms_mismatch"
    VALUATION_BELOW_FLOOR = "valuation_below_floor"
    INVALID_TERMS = "invalid_terms"
    FACILITY_ID_CONFLICT = "facility_id_conflict"


class PrepaymentReasonCode(StrEnum):
    APPLIED = "applied"
    UNKNOWN_FACILITY = "unknown_facility"
    NOTHING_OUTSTANDING = "nothing_outstanding"
    INVALID_AMOUNT = "invalid_amount"
    BELOW_CASH_BUFFER = "below_cash_buffer"
    NOT_PREPAYABLE = "not_prepayable"


@dataclass(frozen=True)
class EquityValuationEvidence:
    """Canonical evidence required for an ordinary equity commitment."""

    ttm_net_revenue: float
    valuation_multiple: float
    minimum_pre_money_valuation: float
    implied_pre_money_valuation: float | None
    equity_dilution_pct: float

    def audit_detail(self) -> dict[str, object]:
        return {
            "ttm_net_revenue": self.ttm_net_revenue,
            "valuation_multiple": self.valuation_multiple,
            "minimum_pre_money_valuation": self.minimum_pre_money_valuation,
            "implied_pre_money_valuation": self.implied_pre_money_valuation,
            "equity_dilution_pct": self.equity_dilution_pct,
        }


@dataclass(frozen=True)
class InsolvencyRescueEquityTerms:
    """Explicit exemption for equity issued only in the terminal rescue path."""

    equity_dilution_pct: float


EquityTerms = EquityValuationEvidence | InsolvencyRescueEquityTerms


def ttm_net_revenue(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float:
    """Net revenue earned in the 365 days immediately before ``sim_date``."""
    value = conn.execute(
        "SELECT coalesce(sum(net_revenue), 0)::DOUBLE "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=365), sim_date],
    ).fetchone()[0]
    return round(max(0.0, float(value or 0.0)), 2)


def minimum_equity_pre_money_valuation(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float:
    """Hard equity floor: two times trailing-twelve-month net revenue."""
    return round(ttm_net_revenue(conn, sim_date) * EQUITY_TTM_REVENUE_MULTIPLE, 2)


def implied_pre_money_valuation(
    proceeds: float,
    dilution_pct: float,
) -> float | None:
    """Pre-money value implied by proceeds and post-money ownership sold."""
    amount = float(proceeds)
    dilution = float(dilution_pct)
    if amount <= 0 or dilution <= 0 or dilution >= 1:
        return None
    return round(amount * (1.0 - dilution) / dilution, 2)


def equity_valuation_evidence(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    proceeds: float,
    dilution_pct: float,
) -> EquityValuationEvidence:
    """Build the only ordinary-equity evidence the ERP will accept."""
    revenue = ttm_net_revenue(conn, sim_date)
    return EquityValuationEvidence(
        ttm_net_revenue=revenue,
        valuation_multiple=EQUITY_TTM_REVENUE_MULTIPLE,
        minimum_pre_money_valuation=round(
            revenue * EQUITY_TTM_REVENUE_MULTIPLE,
            2,
        ),
        implied_pre_money_valuation=implied_pre_money_valuation(
            proceeds,
            dilution_pct,
        ),
        equity_dilution_pct=float(dilution_pct),
    )


def remaining_term_months(sim_date: date, maturity_date: date | None) -> int:
    """Monthly payment dates left, counting today, through maturity.

    Principal is repaid on month starts, so what matters is how many of those
    remain rather than the elapsed calendar. A facility maturing this month has
    one payment left, which is why the count is inclusive.
    """
    if maturity_date is None:
        return DEFAULT_AMORTIZATION_TERM_MONTHS
    months = (
        (maturity_date.year - sim_date.year) * 12
        + (maturity_date.month - sim_date.month)
        + 1
    )
    return max(1, months)


def scheduled_principal_payment(
    outstanding: float,
    sim_date: date,
    maturity_date: date | None,
) -> float:
    """Level principal: the balance spread evenly over the payments that remain.

    The brief for this schedule was `principal / term_months` — $5M over 48
    months is about $104K a month — and for a facility drawn in full at signing
    that is exactly what this returns, every month, until the balance is gone.
    Restating it against the *remaining* term instead of the original one buys
    two things the fixed quotient cannot. A facility inherited mid-life, whose
    row records a balance and a maturity but no original schedule, amortises
    smoothly to zero on its maturity date rather than ballooning; and a later
    draw against an open commitment is absorbed into the payments that are left
    instead of extending past the date the money is due.
    """
    balance = round(float(outstanding), 2)
    if balance <= 0:
        return 0.0
    months = remaining_term_months(sim_date, maturity_date)
    return min(balance, round(balance / months, 2))


@dataclass(frozen=True)
class CommitFacility:
    command_id: str
    sim_date: date
    decision_id: str
    approved: bool
    requested_amount: float
    facility_id: str
    facility_type: FacilityType
    lender: str
    principal: float
    interest_rate: float
    term_months: int
    actor_id: str
    fee: float = 0.0
    covenants: str = ""
    owed: float | None = None
    decline_reason: ReasonCode = ReasonCode.LENDER_DECLINED
    equity_terms: EquityTerms | None = None


@dataclass(frozen=True)
class CommandResult:
    facility_id: str
    outcome: Literal["accepted", "rejected"]
    reason_code: ReasonCode
    proceeds: float
    changed: bool

    @property
    def applied(self) -> bool:
        return self.outcome == "accepted"


def _event_id(command: CommitFacility) -> str:
    return f"EVT-FINANCE-LOAN-{command.command_id}"


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _fingerprint(value: object) -> str:
    return sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _command_payload(command: CommitFacility) -> dict[str, object]:
    payload: dict[str, object] = {
        "command_id": command.command_id,
        "sim_date": command.sim_date.isoformat(),
        "decision_id": command.decision_id,
        "approved": command.approved,
        "requested_amount": float(command.requested_amount),
        "facility_id": command.facility_id,
        "facility_type": command.facility_type,
        "lender": command.lender,
        "principal": float(command.principal),
        "interest_rate": float(command.interest_rate),
        "term_months": int(command.term_months),
        "actor_id": command.actor_id,
        "fee": float(command.fee),
        "covenants": command.covenants,
        "owed": None if command.owed is None else float(command.owed),
    }
    # Preserve the fingerprint shape of historical/default commands. Only a
    # caller exercising a newer rejection gate adds these fields.
    if command.decline_reason is not ReasonCode.LENDER_DECLINED:
        payload["decline_reason"] = command.decline_reason.value
    if isinstance(command.equity_terms, EquityValuationEvidence):
        # Keep the serialized key used by the first guardrail release so those
        # decisions remain exact-fingerprint replayable.
        payload["audit_detail"] = command.equity_terms.audit_detail()
    elif isinstance(command.equity_terms, InsolvencyRescueEquityTerms):
        payload["insolvency_rescue_equity"] = {
            "equity_dilution_pct": command.equity_terms.equity_dilution_pct,
        }
    return payload


def _command_fingerprints(command: CommitFacility) -> set[str]:
    payload = _command_payload(command)
    fingerprints = {_fingerprint(payload)}
    if isinstance(command.equity_terms, InsolvencyRescueEquityTerms):
        # Rescue equity predates explicit exemption terms. Existing rescue
        # events keep their original fingerprint; all new ones carry the typed
        # exemption above.
        payload.pop("insolvency_rescue_equity")
        fingerprints.add(_fingerprint(payload))
    return fingerprints


def _equity_audit_detail(command: CommitFacility) -> dict[str, object]:
    if isinstance(command.equity_terms, EquityValuationEvidence):
        return command.equity_terms.audit_detail()
    if isinstance(command.equity_terms, InsolvencyRescueEquityTerms):
        return {
            "equity_commitment_purpose": "insolvency_rescue",
            "equity_dilution_pct": command.equity_terms.equity_dilution_pct,
        }
    return {}


def _facility_payload(row: tuple[object, ...]) -> dict[str, object]:
    """Canonical immutable commitment terms, excluding lifecycle balances.

    ``drawn_amount`` is deliberately absent. A commitment facility's drawn
    balance moves every time the company borrows against it or repays, and this
    fingerprint exists to prove the *terms* the counterparty agreed to have not
    been rewritten — not to freeze the balance the document later carries.
    """
    return {
        "facility_id": str(row[0]),
        "lender": str(row[1] or ""),
        "facility_type": str(row[2] or ""),
        "principal": float(row[3] or 0.0),
        "interest_rate": float(row[4] or 0.0),
        "origination_date": row[5].isoformat() if row[5] is not None else None,
        "maturity_date": row[6].isoformat() if row[6] is not None else None,
        "committed_amount": None if row[11] is None else float(row[11]),
        "origination_fee": None if row[12] is None else float(row[12]),
        "covenant_notes": str(row[9] or ""),
    }


def _legacy_facility_payload(row: tuple[object, ...]) -> dict[str, object]:
    """The fingerprint shape used before facilities carried a commitment.

    Events recorded under the old shape are history and stay verifiable: their
    facility was funded in full at origination, so its ``drawn_amount`` is part
    of the immutable terms rather than a balance that still moves.
    """
    return {
        "facility_id": str(row[0]),
        "lender": str(row[1] or ""),
        "facility_type": str(row[2] or ""),
        "principal": float(row[3] or 0.0),
        "interest_rate": float(row[4] or 0.0),
        "origination_date": row[5].isoformat() if row[5] is not None else None,
        "maturity_date": row[6].isoformat() if row[6] is not None else None,
        "drawn_amount": float(row[7] or 0.0),
        "covenant_notes": str(row[9] or ""),
    }


def _facility_row(
    conn: duckdb.DuckDBPyConnection,
    facility_id: str,
) -> tuple[object, ...] | None:
    return conn.execute(
        """
        SELECT facility_id, lender, facility_type, principal, interest_rate,
               origination_date, maturity_date, drawn_amount,
               outstanding_balance, covenant_notes, status,
               committed_amount, origination_fee
        FROM finance.debt_facilities
        WHERE facility_id = ?
        """,
        [facility_id],
    ).fetchone()


def _replay_result(
    conn: duckdb.DuckDBPyConnection,
    command: CommitFacility,
    *,
    actor_id: str,
) -> CommandResult | None:
    row = conn.execute(
        """
        SELECT sim_date, workflow, event_type, actor_id, document_type,
               document_id, outcome, reason_code, correlation_id,
               causation_type, causation_id, detail
        FROM workflow.events
        WHERE event_id = ?
        """,
        [_event_id(command)],
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[11]) if isinstance(row[11], str) else (row[11] or {})
    expected = {
        "sim_date": command.sim_date,
        "workflow": WORKFLOW,
        "event_type": EVENT_TYPE,
        "actor_id": actor_id,
        "document_type": "debt_facility",
        "document_id": command.facility_id,
        "correlation_id": command.decision_id,
        "causation_type": "agent_decision",
        "causation_id": command.decision_id,
    }
    actual = {
        "sim_date": row[0],
        "workflow": row[1],
        "event_type": row[2],
        "actor_id": row[3],
        "document_type": row[4],
        "document_id": row[5],
        "correlation_id": row[8],
        "causation_type": row[9],
        "causation_id": row[10],
    }
    if (
        actual != expected
        or detail.get("command_fingerprint") not in _command_fingerprints(command)
    ):
        raise ValueError(
            "financing command ID collision with different payload: "
            f"{command.command_id}"
        )
    return CommandResult(
        facility_id=str(row[5]),
        outcome=str(row[6]),
        reason_code=ReasonCode(str(row[7])),
        proceeds=float(detail.get("proceeds") or 0.0),
        changed=False,
    )


def _invalid_reason(command: CommitFacility) -> str | None:
    text_fields = {
        "command_id": command.command_id,
        "decision_id": command.decision_id,
        "facility_id": command.facility_id,
        "lender": command.lender,
        "actor_id": command.actor_id,
    }
    if any(not isinstance(value, str) or not value.strip() for value in text_fields.values()):
        return "required_text"
    values = (
        command.requested_amount,
        command.principal,
        command.interest_rate,
        command.fee,
    )
    if command.owed is not None:
        values = (*values, command.owed)
    if any(not math.isfinite(float(value)) for value in values):
        return "non_finite_amount"
    if command.facility_type not in _FACILITY_TYPES:
        return "unknown_facility_type"
    if command.requested_amount < 0 or command.principal < 0:
        return "negative_amount"
    if command.fee < 0 or command.fee > command.principal:
        return "invalid_fee"
    if command.interest_rate < 0 or command.interest_rate > 1:
        return "invalid_interest_rate"
    if not isinstance(command.term_months, int) or command.term_months <= 0:
        return "invalid_term"
    if command.owed is not None and (
        command.owed < 0 or command.owed > command.principal
    ):
        return "invalid_outstanding_balance"
    if len(command.covenants) > 4_000:
        return "covenants_too_long"
    if command.facility_type == "forbearance":
        if command.principal != 0 or command.fee != 0 or (command.owed or 0) != 0:
            return "invalid_forbearance_amount"
    elif command.principal <= 0:
        return "non_positive_principal"
    return None


def _invalid_equity_terms(
    conn: duckdb.DuckDBPyConnection,
    command: CommitFacility,
) -> str | None:
    terms = command.equity_terms
    if command.facility_type != "equity":
        return "unexpected_equity_terms" if terms is not None else None
    if not command.approved:
        return None
    if terms is None:
        return "missing_equity_terms"
    if not isinstance(
        terms,
        (EquityValuationEvidence, InsolvencyRescueEquityTerms),
    ):
        return "unknown_equity_terms"
    dilution = float(terms.equity_dilution_pct)
    if not math.isfinite(dilution) or dilution <= 0 or dilution >= 1:
        return "invalid_equity_dilution"
    if isinstance(terms, InsolvencyRescueEquityTerms):
        rescue_id = f"RESCUE-{command.sim_date:%Y%m%d}"
        is_rescue = (
            command.command_id == rescue_id
            and command.decision_id == rescue_id
            and command.facility_id == f"FAC-{rescue_id}"
            and command.actor_id
            == "anchor_commercial_bank_special_situations"
            and command.lender
            == "Anchor Commercial Bank special situations"
        )
        return None if is_rescue else "invalid_insolvency_rescue_equity"
    expected = equity_valuation_evidence(
        conn,
        command.sim_date,
        command.principal,
        dilution,
    )
    return None if terms == expected else "equity_valuation_evidence_mismatch"


def _valuation_below_floor(command: CommitFacility) -> bool:
    terms = command.equity_terms
    return bool(
        command.approved
        and isinstance(terms, EquityValuationEvidence)
        and (
            terms.implied_pre_money_valuation is None
            or terms.implied_pre_money_valuation
            < terms.minimum_pre_money_valuation
        )
    )


def commit_facility(
    conn: duckdb.DuckDBPyConnection,
    command: CommitFacility,
) -> CommandResult:
    """Apply or reject one exact financing commitment."""
    base_invalid = _invalid_reason(command)
    equity_invalid = (
        _invalid_equity_terms(conn, command)
        if base_invalid is None
        else None
    )
    valuation_below_floor = bool(
        base_invalid is None
        and equity_invalid is None
        and _valuation_below_floor(command)
    )
    actor_id = (
        "equity_valuation_gate"
        if valuation_below_floor
        else command.actor_id
    )
    replay = _replay_result(conn, command, actor_id=actor_id)
    if replay is not None:
        return replay

    invalid = base_invalid or equity_invalid
    command_fingerprint = _fingerprint(_command_payload(command))
    existing = _facility_row(conn, command.facility_id)
    maturity_date = command.sim_date + timedelta(
        days=int(command.term_months * 30.44)
    )
    # A commitment facility funds nothing today. The company has a right to
    # borrow up to `committed`, pays the closing fee either way, and owes only
    # what it has actually drawn — so an opening balance a caller supplied in
    # `owed` does not apply to one: there is nothing owed until a draw.
    commitment = command.facility_type in COMMITMENT_FACILITY_TYPES
    committed = round(command.principal, 2) if commitment else None
    fee = round(command.fee, 2)
    proceeds = 0.0 if commitment else round(command.principal - command.fee, 2)
    drawn = 0.0 if commitment else proceeds
    outstanding = (
        0.0
        if commitment
        else round(command.principal if command.owed is None else command.owed, 2)
    )
    facility_fingerprint: str | None = None

    if not command.approved:
        outcome = "rejected"
        reason = command.decline_reason
        to_status = "declined"
        proceeds = 0.0
    elif invalid is not None:
        outcome = "rejected"
        reason = ReasonCode.INVALID_TERMS
        to_status = "rejected"
        proceeds = 0.0
    elif valuation_below_floor:
        outcome = "rejected"
        reason = ReasonCode.VALUATION_BELOW_FLOOR
        to_status = "declined"
        proceeds = 0.0
    elif existing is not None:
        outcome = "rejected"
        reason = ReasonCode.FACILITY_ID_CONFLICT
        to_status = str(existing[10] or "existing")
        proceeds = 0.0
    else:
        outcome = "accepted"
        reason = ReasonCode.APPLIED
        to_status = "active"
        conn.execute(
            """
            INSERT INTO finance.debt_facilities
                (facility_id, lender, facility_type, principal, interest_rate,
                 origination_date, maturity_date, drawn_amount,
                 outstanding_balance, covenant_notes, status,
                 committed_amount, origination_fee)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            [
                command.facility_id,
                command.lender,
                command.facility_type,
                round(command.principal, 2),
                command.interest_rate,
                command.sim_date,
                maturity_date,
                drawn,
                outstanding,
                command.covenants,
                committed,
                fee if commitment else None,
            ],
        )
        persisted = _facility_row(conn, command.facility_id)
        assert persisted is not None
        facility_fingerprint = _fingerprint(_facility_payload(persisted))

    audit.record_event(
        conn,
        event_id=_event_id(command),
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=EVENT_TYPE,
        actor_type="counterparty",
        actor_id=actor_id,
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.decision_id,
        document_type="debt_facility",
        document_id=command.facility_id,
        from_status=None,
        to_status=to_status,
        outcome=outcome,
        reason_code=reason.value,
        detail={
            **_equity_audit_detail(command),
            "command_fingerprint": command_fingerprint,
            "facility_fingerprint": facility_fingerprint,
            "requested_amount": round(command.requested_amount, 2),
            "principal": round(command.principal, 2),
            "committed_amount": committed if outcome == "accepted" else None,
            "origination_fee": fee if outcome == "accepted" else 0.0,
            "proceeds": proceeds,
            "invalid_term": invalid,
        },
    )
    return CommandResult(
        facility_id=command.facility_id,
        outcome=outcome,
        reason_code=reason,
        proceeds=proceeds,
        changed=outcome == "accepted",
    )


@dataclass(frozen=True)
class AuthorizePrepayment:
    command_id: str
    sim_date: date
    decision_id: str
    facility_id: str
    amount: float
    actor_id: str


@dataclass(frozen=True)
class PrepaymentResult:
    prepayment_id: str
    outcome: Literal["accepted", "rejected"]
    reason_code: PrepaymentReasonCode
    amount: float
    changed: bool

    @property
    def applied(self) -> bool:
        return self.outcome == "accepted"


def _prepayment_id(command: AuthorizePrepayment) -> str:
    return f"PREPAY-{command.command_id}"


def _prepayment_event_id(command: AuthorizePrepayment) -> str:
    return f"EVT-FINANCE-PREPAY-{command.command_id}"


def _canonical_amount(amount: float) -> float | str:
    """A hashable stand-in for an amount, including the ones JSON cannot hold.

    A NaN or infinite ask is a rejection this command has a reason code for, not
    a crash: `_canonical_json` refuses non-finite floats, so serializing the raw
    value took the fingerprint out through `ValueError` before the rejection
    event could be written. The name is kept instead of the number, which leaves
    NaN and each infinity distinguishable — two malformed asks reusing one
    command id are still two different payloads.
    """
    value = float(amount)
    return value if math.isfinite(value) else repr(value)


def _prepayment_payload(command: AuthorizePrepayment) -> dict[str, object]:
    return {
        "command_id": command.command_id,
        "sim_date": command.sim_date.isoformat(),
        "decision_id": command.decision_id,
        "facility_id": command.facility_id,
        "amount": _canonical_amount(command.amount),
        "actor_id": command.actor_id,
    }


def _prepayment_replay(
    conn: duckdb.DuckDBPyConnection,
    command: AuthorizePrepayment,
) -> PrepaymentResult | None:
    """The stored result for this exact command, or nothing if it is new.

    Command ids here are the decision date plus an ordinal, so a re-planned day
    can hand the same id to a different ask. Returning the stored result for one
    of those would report the new ask as authorized while the durable row and its
    event still described the old one, so a reused id with a changed payload is
    refused outright rather than answered — the same guard `commit_facility` uses.
    """
    row = conn.execute(
        "SELECT outcome, reason_code, detail FROM workflow.events WHERE event_id = ?",
        [_prepayment_event_id(command)],
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[2]) if isinstance(row[2], str) else (row[2] or {})
    if detail.get("command_fingerprint") != _fingerprint(
        _prepayment_payload(command)
    ):
        raise ValueError(
            "prepayment command ID collision with different payload: "
            f"{command.command_id}"
        )
    return PrepaymentResult(
        prepayment_id=_prepayment_id(command),
        outcome=str(row[0]),
        reason_code=PrepaymentReasonCode(str(row[1])),
        amount=float(detail.get("prepayment_amount") or 0.0),
        changed=False,
    )


def authorize_prepayment(
    conn: duckdb.DuckDBPyConnection,
    command: AuthorizePrepayment,
) -> PrepaymentResult:
    """Authorize one voluntary early paydown against a facility.

    Sitting on borrowed cash costs the spread between what the facility charges
    and nothing, so retiring principal early is a real lever — but it is only a
    lever if it cannot be used to run the company dry. The ask is capped at what
    is actually outstanding and refused outright when paying it would take cash
    below the minimum buffer. What this writes is the authorization; the cash
    leaves in :func:`engine.financing._pay_authorized_prepayments`, inside the
    day, so the payment reconciles against ledger cash like every other flow.
    """
    replay = _prepayment_replay(conn, command)
    if replay is not None:
        return replay

    prepayment_id = _prepayment_id(command)
    requested = float(command.amount)
    facility = conn.execute(
        "SELECT coalesce(outstanding_balance, 0)::DOUBLE, coalesce(status, 'active'), "
        "       coalesce(facility_type, '') "
        "FROM finance.debt_facilities WHERE facility_id = ?",
        [command.facility_id],
    ).fetchone()
    outstanding = float(facility[0]) if facility else 0.0
    amount = 0.0
    reservation = None

    if not math.isfinite(requested) or requested <= 0:
        reason = PrepaymentReasonCode.INVALID_AMOUNT
    elif facility is None or str(facility[1]) in _SETTLED_STATUSES:
        reason = PrepaymentReasonCode.UNKNOWN_FACILITY
    # A revolver is already swept against the cash buffer every close, and its
    # utilization lives in both `drawn_amount` and `outstanding_balance`. Paying
    # one down here would move half of that pair and desync the line.
    elif str(facility[2]) not in AMORTIZING_FACILITY_TYPES:
        reason = PrepaymentReasonCode.NOT_PREPAYABLE
    elif outstanding <= 0:
        reason = PrepaymentReasonCode.NOTHING_OUTSTANDING
    else:
        amount = round(min(requested, outstanding), 2)
        reservation = evaluate_liquidity_reservation(
            conn,
            command.sim_date,
            amount,
            available_liquidity=_prior_closing_cash(conn, command.sim_date),
        )
        reason = (
            PrepaymentReasonCode.APPLIED
            if reservation.affordable
            else PrepaymentReasonCode.BELOW_CASH_BUFFER
        )

    applied = reason is PrepaymentReasonCode.APPLIED
    if applied:
        conn.execute(
            "INSERT OR REPLACE INTO finance.debt_prepayments "
            "(prepayment_id, sim_date, facility_id, amount, decision_id, status) "
            "VALUES (?, ?, ?, ?, ?, 'authorized')",
            [
                prepayment_id,
                command.sim_date,
                command.facility_id,
                amount,
                command.decision_id,
            ],
        )
    else:
        amount = 0.0

    audit.record_event(
        conn,
        event_id=_prepayment_event_id(command),
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=PREPAYMENT_EVENT_TYPE,
        actor_type="agent",
        actor_id=command.actor_id,
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.decision_id,
        document_type="debt_prepayment",
        document_id=prepayment_id,
        from_status="requested",
        to_status="authorized" if applied else "rejected",
        outcome="accepted" if applied else "rejected",
        reason_code=reason.value,
        detail={
            "command_fingerprint": _fingerprint(_prepayment_payload(command)),
            "facility_id": command.facility_id,
            "requested_amount": (
                round(requested, 2) if math.isfinite(requested) else None
            ),
            "prepayment_amount": amount,
            "outstanding_balance": round(outstanding, 2),
            "available_cash": (
                reservation.available_liquidity if reservation else None
            ),
            "minimum_cash_buffer": (
                reservation.minimum_cash_buffer if reservation else None
            ),
        },
    )
    return PrepaymentResult(
        prepayment_id=prepayment_id,
        outcome="accepted" if applied else "rejected",
        reason_code=reason,
        amount=amount,
        changed=applied,
    )


def _prior_closing_cash(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float:
    """Cash in the account this morning — not liquidity.

    A prepayment is only allowed out of money the company has. Counting undrawn
    revolver headroom here would let it retire term debt by borrowing on a line
    that prices higher, which is a worse balance sheet dressed up as discipline.
    """
    row = conn.execute(
        "SELECT closing_cash::DOUBLE FROM finance.cash_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return float(row[0] or 0.0) if row else 0.0


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Reject accepted lifecycle rows whose facility document drifted."""
    _assert_consistent_where(conn, "e.sim_date = ?", [sim_date])


def assert_consistent(conn: duckdb.DuckDBPyConnection) -> None:
    """Audit every financing commitment against its live facility document."""
    _assert_consistent_where(conn, "true", [])


def _assert_consistent_where(
    conn: duckdb.DuckDBPyConnection,
    where: str,
    params: list[object],
) -> None:
    rows = conn.execute(
        f"""
        SELECT e.event_id, e.document_id, e.detail,
               f.facility_id, f.lender, f.facility_type, f.principal,
               f.interest_rate, f.origination_date, f.maturity_date,
               f.drawn_amount, f.outstanding_balance, f.covenant_notes, f.status,
               f.committed_amount, f.origination_fee
        FROM workflow.events e
        LEFT JOIN finance.debt_facilities f ON f.facility_id = e.document_id
        WHERE {where}
          AND e.workflow = ? AND e.event_type = ? AND e.outcome = 'accepted'
        ORDER BY e.event_id
        """,
        [*params, WORKFLOW, EVENT_TYPE],
    ).fetchall()
    bad: list[str] = []
    for row in rows:
        detail = json.loads(row[2]) if isinstance(row[2], str) else (row[2] or {})
        if row[3] is None:
            bad.append(str(row[0]))
            continue
        facility = tuple(row[3:])
        accepted = {
            _fingerprint(_facility_payload(facility)),
            _fingerprint(_legacy_facility_payload(facility)),
        }
        if detail.get("facility_fingerprint") not in accepted:
            bad.append(str(row[0]))
    if bad:
        raise RuntimeError(
            "financing facility lifecycle is inconsistent: "
            + ", ".join(bad[:10])
        )


__all__ = [
    "AMORTIZING_FACILITY_TYPES",
    "AuthorizePrepayment",
    "COMMITMENT_FACILITY_TYPES",
    "CommandResult",
    "CommitFacility",
    "DEFAULT_AMORTIZATION_TERM_MONTHS",
    "EQUITY_TTM_REVENUE_MULTIPLE",
    "EVENT_TYPE",
    "EquityTerms",
    "EquityValuationEvidence",
    "FacilityType",
    "InsolvencyRescueEquityTerms",
    "PREPAYMENT_EVENT_TYPE",
    "PrepaymentReasonCode",
    "PrepaymentResult",
    "ReasonCode",
    "WORKFLOW",
    "assert_consistent",
    "assert_day_commit_consistent",
    "authorize_prepayment",
    "commit_facility",
    "equity_valuation_evidence",
    "implied_pre_money_valuation",
    "minimum_equity_pre_money_valuation",
    "remaining_term_months",
    "scheduled_principal_payment",
    "ttm_net_revenue",
]
