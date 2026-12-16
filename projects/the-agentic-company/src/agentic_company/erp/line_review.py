"""ERP-owned retailer line-review application lifecycle.

The negotiating agents can propose terms, but this module alone mutates the
retail contract and placement graph. Commands are immutable, validated against
authoritative catalog/account state, and leave one causal workflow event for
both successful and rejected applications.
"""

from __future__ import annotations

import json
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.agents.schemas import LineReviewOutcome
from agentic_company.db.bulk import insert_rows
from agentic_company.engine.simtime import fiscal_quarter
from agentic_company.erp import audit
from agentic_company.state import append_run_log

MIN_GROSS_MARGIN_PCT = 0.10
WORKFLOW = "order_to_cash"
EVENT_TYPE = "retailer_line_review_application"


class LineReviewReasonCode(StrEnum):
    APPLIED = "applied"
    ACTIVE_CONTRACT = "active_contract"
    ACCOUNT_MISMATCH = "account_mismatch"
    UNKNOWN_ACCOUNT = "unknown_account"
    UNKNOWN_SKU = "unknown_sku"
    INCOHERENT_OUTCOME = "incoherent_outcome"
    PRICE_BELOW_MARGIN_FLOOR = "price_below_margin_floor"
    REVIEW_ID_CONFLICT = "review_id_conflict"


@dataclass(frozen=True)
class ApplyLineReview:
    sim_date: date
    account_id: str
    outcome: LineReviewOutcome
    causation_id: str

    @property
    def review_id(self) -> str:
        return f"LR-{self.sim_date:%Y%m%d}-{self.account_id}"


@dataclass(frozen=True)
class RecordSkippedLineReview:
    sim_date: date
    account_id: str
    contract_start: date | None
    contract_end: date
    causation_id: str

    @property
    def review_id(self) -> str:
        return f"LR-{self.sim_date:%Y%m%d}-{self.account_id}"


@dataclass(frozen=True)
class LineReviewApplicationResult:
    review_id: str
    application_outcome: str
    reason_code: LineReviewReasonCode

    @property
    def applied(self) -> bool:
        return self.application_outcome == "applied"


def apply_line_review(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyLineReview,
) -> LineReviewApplicationResult:
    """Validate and atomically apply one negotiated retailer contract."""
    review_id = command.review_id
    outcome = command.outcome
    ruling = _outcome_payload(outcome)
    prior_application = conn.execute(
        "SELECT application_outcome, reason_code, ruling_payload "
        "FROM wholesale.line_reviews WHERE line_review_id = ?",
        [review_id],
    ).fetchone()
    if prior_application is not None:
        stored = _json_object(prior_application[2])
        if _stored_outcome(stored) == ruling:
            result = LineReviewApplicationResult(
                review_id,
                str(prior_application[0] or "rejected"),
                LineReviewReasonCode(
                    str(
                        prior_application[1]
                        or LineReviewReasonCode.REVIEW_ID_CONFLICT
                    )
                ),
            )
            _record_event(conn, command, result, _review_placement_ids(conn, review_id))
            return result
        append_run_log(
            conn,
            command.sim_date,
            "WARN",
            "erp.line_review",
            "line-review command identity collision",
            {
                "review": review_id,
                "reason_code": LineReviewReasonCode.REVIEW_ID_CONFLICT,
            },
        )
        return LineReviewApplicationResult(
            review_id,
            "rejected",
            LineReviewReasonCode.REVIEW_ID_CONFLICT,
        )

    account = conn.execute(
        "SELECT coalesce(status, 'active'), contract_start_date, "
        "       contract_end_date, fill_rate_requirement, chargeback_rate "
        "FROM wholesale.retail_accounts WHERE account_id = ?",
        [command.account_id],
    ).fetchone()
    if account is None or account[0] != "active":
        return _reject(
            conn, command, LineReviewReasonCode.UNKNOWN_ACCOUNT
        )
    if outcome.account_id != command.account_id:
        return _reject(
            conn, command, LineReviewReasonCode.ACCOUNT_MISMATCH
        )
    if account[2] is not None and account[2] >= command.sim_date:
        return _reject(
            conn,
            command,
            LineReviewReasonCode.ACTIVE_CONTRACT,
            detail={
                "contract_start_date": (
                    account[1].isoformat() if account[1] is not None else None
                ),
                "contract_end_date": account[2].isoformat(),
            },
        )

    catalog = {
        str(sku): (float(unit_cost or 0.0), float(list_price or 0.0))
        for sku, unit_cost, list_price in conn.execute(
            "SELECT sku, unit_cost, list_price FROM catalog.skus "
            "WHERE coalesce(is_active, true)"
        ).fetchall()
    }
    unknown_skus = set(outcome.skus_awarded) - set(catalog)
    unknown_skus.update(
        concession.sku
        for concession in outcome.sku_price_concessions
        if concession.sku not in catalog
    )
    if unknown_skus:
        return _reject(
            conn,
            command,
            LineReviewReasonCode.UNKNOWN_SKU,
            detail={"unknown_skus": sorted(unknown_skus)},
        )

    prior_rows = _active_placement_rows(conn, command.account_id)
    existing: dict[str, tuple[int, float, int]] = {}
    for row in prior_rows:
        sku = str(row["sku"])
        price = float(row["wholesale_price"] or 0.0)
        base_price = float(row["base_wholesale_price"] or price)
        prior_doors, prior_base, prior_target = existing.get(
            sku, (0, base_price, 0)
        )
        existing[sku] = (
            prior_doors + int(row["doors"] or 0),
            prior_base,
            prior_target + int(row["weekly_sellthrough_target"] or 0),
        )

    awarded = list(outcome.skus_awarded)
    allocated_doors = {
        award.sku: award.doors for award in outcome.sku_door_awards
    }
    prior_total = _doors_total(prior_rows)
    if (
        (outcome.outcome == "won" and outcome.doors_awarded <= prior_total)
        or (outcome.outcome == "kept" and outcome.doors_awarded != prior_total)
        or (outcome.outcome == "reduced" and outcome.doors_awarded >= prior_total)
    ):
        return _reject(
            conn,
            command,
            LineReviewReasonCode.INCOHERENT_OUTCOME,
            detail={
                "prior_doors": prior_total,
                "proposed_doors": outcome.doors_awarded,
                "proposed_outcome": outcome.outcome,
            },
        )

    sku_concessions = {
        concession.sku: concession.concession_pct
        for concession in outcome.sku_price_concessions
    }
    inherited_targets = _renewed_weekly_targets(
        conn,
        command.account_id,
        command.sim_date,
        prior=existing,
        awarded_doors=allocated_doors,
    )
    placement_rows = []
    for sku in awarded:
        _prior_doors, base_price, _prior_target = existing.get(
            sku, (0, 0.0, 0)
        )
        base_price = base_price or _default_wholesale_price(conn, sku)
        concession_pct = sku_concessions.get(
            sku, outcome.price_concession_pct
        )
        price = round(base_price * (1.0 - concession_pct), 2)
        unit_cost = catalog[sku][0]
        gross_margin = (price - unit_cost) / price if price > 0 else -1.0
        if gross_margin < MIN_GROSS_MARGIN_PCT:
            return _reject(
                conn,
                command,
                LineReviewReasonCode.PRICE_BELOW_MARGIN_FLOOR,
                detail={
                    "sku": sku,
                    "base_wholesale_price": round(base_price, 2),
                    "proposed_wholesale_price": price,
                    "unit_cost": round(unit_cost, 2),
                    "gross_margin_pct": round(gross_margin, 4),
                    "minimum_gross_margin_pct": MIN_GROSS_MARGIN_PCT,
                },
            )
        placement_rows.append(
            (
                _placement_id(review_id, command.account_id, sku),
                command.account_id,
                sku,
                command.sim_date,
                _contract_end(command.sim_date, outcome.term_months),
                allocated_doors[sku],
                price,
                round(base_price, 2),
                inherited_targets.get(sku, 0),
                review_id,
                "active",
            )
        )

    contract_end = (
        None
        if outcome.outcome == "lost"
        else _contract_end(command.sim_date, outcome.term_months)
    )
    prior_account = {
        "contract_start_date": (
            account[1].isoformat() if account[1] is not None else None
        ),
        "contract_end_date": (
            account[2].isoformat() if account[2] is not None else None
        ),
        "fill_rate_requirement": (
            float(account[3]) if account[3] is not None else None
        ),
        "chargeback_rate": (
            float(account[4]) if account[4] is not None else None
        ),
    }
    persisted_payload = _lifecycle_payload(
        ruling,
        prior_account=prior_account,
        prior_placements=prior_rows,
    )
    conn.execute(
        "UPDATE wholesale.placements SET status = 'ended', end_date = ? "
        "WHERE account_id = ? AND coalesce(status, 'active') = 'active'",
        [command.sim_date - timedelta(days=1), command.account_id],
    )
    if placement_rows:
        insert_rows(
            conn,
            "wholesale.placements",
            [
                "placement_id",
                "account_id",
                "sku",
                "start_date",
                "end_date",
                "doors",
                "wholesale_price",
                "base_wholesale_price",
                "weekly_sellthrough_target",
                "line_review_id",
                "status",
            ],
            placement_rows,
        )
    conn.execute(
        "UPDATE wholesale.retail_accounts "
        "SET fill_rate_requirement = ?, chargeback_rate = ?, "
        "    contract_start_date = ?, contract_end_date = ? "
        "WHERE account_id = ?",
        [
            outcome.fill_rate_requirement,
            outcome.chargeback_rate,
            None if outcome.outcome == "lost" else command.sim_date,
            contract_end,
            command.account_id,
        ],
    )
    _insert_review(
        conn,
        command.sim_date,
        command.account_id,
        outcome=outcome.outcome,
        skus_presented=len(existing),
        skus_awarded=len(placement_rows),
        doors_awarded=outcome.doors_awarded,
        price_concession_pct=outcome.price_concession_pct,
        fill_rate_requirement=outcome.fill_rate_requirement,
        chargeback_rate=outcome.chargeback_rate,
        term_months=outcome.term_months,
        contract_start_date=(
            None if outcome.outcome == "lost" else command.sim_date
        ),
        contract_end_date=contract_end,
        application_outcome="applied",
        reason_code=LineReviewReasonCode.APPLIED,
        ruling_payload=persisted_payload,
        notes=outcome.public_message,
    )
    _assert_one_active_placement_per_sku(
        conn, review_id, command.account_id
    )
    result = LineReviewApplicationResult(
        review_id, "applied", LineReviewReasonCode.APPLIED
    )
    placement_ids = sorted(str(row[0]) for row in placement_rows)
    _record_event(conn, command, result, placement_ids)
    append_run_log(
        conn,
        command.sim_date,
        "INFO",
        "erp.line_review",
        f"{command.account_id} line review: {outcome.outcome}",
        {
            "skus": len(placement_rows),
            "doors": outcome.doors_awarded,
            "sku_doors": allocated_doors,
            "concession": outcome.price_concession_pct,
            "dropped": sorted(set(existing) - set(awarded))[:10],
            "contract_end_date": (
                contract_end.isoformat() if contract_end is not None else None
            ),
            "reason_code": LineReviewReasonCode.APPLIED,
        },
    )
    return result


def record_skipped_line_review(
    conn: duckdb.DuckDBPyConnection,
    command: RecordSkippedLineReview,
) -> LineReviewApplicationResult:
    """Persist why a quarterly cadence correctly took no negotiation action."""
    existing = conn.execute(
        "SELECT application_outcome, reason_code FROM wholesale.line_reviews "
        "WHERE line_review_id = ?",
        [command.review_id],
    ).fetchone()
    if existing is not None:
        result = LineReviewApplicationResult(
            command.review_id,
            str(existing[0]),
            LineReviewReasonCode(str(existing[1])),
        )
        _record_skip_event(conn, command, result)
        return result

    skus, doors = conn.execute(
        "SELECT count(DISTINCT sku), coalesce(sum(doors), 0) "
        "FROM wholesale.placements "
        "WHERE account_id = ? AND coalesce(status, 'active') = 'active' "
        "AND (start_date IS NULL OR start_date <= ?) "
        "AND (end_date IS NULL OR end_date >= ?)",
        [command.account_id, command.sim_date, command.sim_date],
    ).fetchone()
    fill_rate, chargeback = conn.execute(
        "SELECT coalesce(fill_rate_requirement, 0.95), "
        "       coalesce(chargeback_rate, 0.02) "
        "FROM wholesale.retail_accounts WHERE account_id = ?",
        [command.account_id],
    ).fetchone()
    payload = json.dumps(
        {
            "account_id": command.account_id,
            "contract_start_date": (
                command.contract_start.isoformat()
                if command.contract_start
                else None
            ),
            "contract_end_date": command.contract_end.isoformat(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    _insert_review(
        conn,
        command.sim_date,
        command.account_id,
        outcome="skipped",
        skus_presented=int(skus or 0),
        skus_awarded=int(skus or 0),
        doors_awarded=int(doors or 0),
        price_concession_pct=0.0,
        fill_rate_requirement=float(fill_rate),
        chargeback_rate=float(chargeback),
        term_months=None,
        contract_start_date=command.contract_start,
        contract_end_date=command.contract_end,
        application_outcome="skipped",
        reason_code=LineReviewReasonCode.ACTIVE_CONTRACT,
        ruling_payload=payload,
        notes=(
            f"Line review skipped for {command.account_id}: the current "
            f"contract runs through {command.contract_end.isoformat()}."
        ),
    )
    result = LineReviewApplicationResult(
        command.review_id,
        "skipped",
        LineReviewReasonCode.ACTIVE_CONTRACT,
    )
    _record_skip_event(conn, command, result)
    append_run_log(
        conn,
        command.sim_date,
        "INFO",
        "erp.line_review",
        "line review skipped while contract is active",
        {
            "review": command.review_id,
            "account_id": command.account_id,
            "contract_end_date": command.contract_end.isoformat(),
            "reason_code": LineReviewReasonCode.ACTIVE_CONTRACT,
        },
    )
    return result


def rewind_day(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Restore contract and placement parents changed by this day's commands."""
    rows = conn.execute(
        "SELECT line_review_id, account_id, application_outcome, ruling_payload "
        "FROM wholesale.line_reviews WHERE sim_date = ? ORDER BY line_review_id",
        [sim_date],
    ).fetchall()
    for review_id, account_id, application_outcome, raw_payload in rows:
        payload = _json_object(raw_payload)
        prior = payload.get("_erp_prior_state")
        if application_outcome == "applied" and isinstance(prior, dict):
            conn.execute(
                "DELETE FROM wholesale.placements WHERE line_review_id = ?",
                [review_id],
            )
            for placement in prior.get("placements") or []:
                if not isinstance(placement, dict):
                    continue
                conn.execute(
                    "UPDATE wholesale.placements SET start_date = ?, "
                    "end_date = ?, status = ? WHERE placement_id = ?",
                    [
                        _optional_date(placement.get("start_date")),
                        _optional_date(placement.get("end_date")),
                        placement.get("status"),
                        placement.get("placement_id"),
                    ],
                )
            account = prior.get("account")
            if isinstance(account, dict):
                conn.execute(
                    "UPDATE wholesale.retail_accounts "
                    "SET contract_start_date = ?, contract_end_date = ?, "
                    "fill_rate_requirement = ?, chargeback_rate = ? "
                    "WHERE account_id = ?",
                    [
                        _optional_date(account.get("contract_start_date")),
                        _optional_date(account.get("contract_end_date")),
                        account.get("fill_rate_requirement"),
                        account.get("chargeback_rate"),
                        account_id,
                    ],
                )
        conn.execute(
            "DELETE FROM wholesale.line_reviews WHERE line_review_id = ?",
            [review_id],
        )


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Reject line-review documents that disagree with events or placements."""
    rows = conn.execute(
        "SELECT line_review_id, account_id, application_outcome, reason_code, "
        "       skus_awarded, doors_awarded, contract_start_date, "
        "       contract_end_date "
        "FROM wholesale.line_reviews WHERE sim_date = ? ORDER BY line_review_id",
        [sim_date],
    ).fetchall()
    for row in rows:
        (
            review_id,
            account_id,
            application_outcome,
            reason_code,
            skus_awarded,
            doors_awarded,
            contract_start,
            contract_end,
        ) = row
        events = conn.execute(
            "SELECT outcome, reason_code, correlation_id FROM workflow.events "
            "WHERE workflow = ? AND event_type = ? AND document_id = ?",
            [WORKFLOW, EVENT_TYPE, review_id],
        ).fetchall()
        if len(events) != 1:
            raise RuntimeError(
                f"line review {review_id} expected one lifecycle event, "
                f"found {len(events)}"
            )
        event_outcome, event_reason, correlation_id = events[0]
        if (
            event_outcome != application_outcome
            or event_reason != reason_code
            or not str(correlation_id or "").strip()
        ):
            raise RuntimeError(
                f"line review {review_id} lifecycle event disagrees"
            )
        placements = conn.execute(
            "SELECT count(*), coalesce(sum(doors), 0) "
            "FROM wholesale.placements WHERE line_review_id = ? "
            "AND coalesce(status, 'active') = 'active'",
            [review_id],
        ).fetchone()
        if application_outcome == "applied":
            if placements != (
                int(skus_awarded or 0),
                int(doors_awarded or 0),
            ):
                raise RuntimeError(
                    f"line review {review_id} placement graph disagrees"
                )
            account = conn.execute(
                "SELECT contract_start_date, contract_end_date "
                "FROM wholesale.retail_accounts WHERE account_id = ?",
                [account_id],
            ).fetchone()
            if account != (contract_start, contract_end):
                raise RuntimeError(
                    f"line review {review_id} account contract disagrees"
                )
        elif placements != (0, 0):
            raise RuntimeError(
                f"line review {review_id} rejection materialized placements"
            )


def _reject(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyLineReview,
    reason_code: LineReviewReasonCode,
    *,
    detail: dict[str, Any] | None = None,
) -> LineReviewApplicationResult:
    existing_count = int(
        conn.execute(
            "SELECT count(*) FROM wholesale.placements "
            "WHERE account_id = ? AND coalesce(status, 'active') = 'active'",
            [command.account_id],
        ).fetchone()[0]
    )
    outcome = command.outcome
    _insert_review(
        conn,
        command.sim_date,
        command.account_id,
        outcome=outcome.outcome,
        skus_presented=existing_count,
        skus_awarded=0,
        doors_awarded=0,
        price_concession_pct=0.0,
        fill_rate_requirement=outcome.fill_rate_requirement,
        chargeback_rate=outcome.chargeback_rate,
        term_months=outcome.term_months,
        contract_start_date=None,
        contract_end_date=None,
        application_outcome="rejected",
        reason_code=reason_code,
        ruling_payload=json.dumps(
            _outcome_payload(outcome),
            sort_keys=True,
            separators=(",", ":"),
        ),
        notes=(
            f"Application rejected for {command.account_id}: "
            f"{reason_code.value}. Existing contract and placements were "
            "left unchanged."
        ),
    )
    result = LineReviewApplicationResult(
        command.review_id, "rejected", reason_code
    )
    _record_event(conn, command, result, [])
    append_run_log(
        conn,
        command.sim_date,
        "WARN",
        "erp.line_review",
        "line-review application rejected",
        {
            "review": command.review_id,
            "reason_code": reason_code,
            **(detail or {}),
        },
    )
    return result


def _record_event(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyLineReview,
    result: LineReviewApplicationResult,
    placement_ids: list[str],
) -> None:
    audit.record_event(
        conn,
        event_id=f"EVT-{result.review_id}",
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=EVENT_TYPE,
        actor_type="external",
        actor_id=command.account_id,
        causation_type="negotiation",
        causation_id=command.causation_id,
        correlation_id=command.account_id,
        document_type="line_review",
        document_id=result.review_id,
        from_status="eligible",
        to_status=result.application_outcome,
        outcome=result.application_outcome,
        reason_code=result.reason_code.value,
        detail={
            "account_id": command.account_id,
            "placement_ids": placement_ids,
        },
    )


def _record_skip_event(
    conn: duckdb.DuckDBPyConnection,
    command: RecordSkippedLineReview,
    result: LineReviewApplicationResult,
) -> None:
    audit.record_event(
        conn,
        event_id=f"EVT-{result.review_id}",
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=EVENT_TYPE,
        actor_type="system",
        actor_id="line_review_scheduler",
        causation_type="decision_cadence",
        causation_id=command.causation_id,
        correlation_id=command.account_id,
        document_type="line_review",
        document_id=result.review_id,
        from_status="contract_active",
        to_status="skipped",
        outcome="skipped",
        reason_code=result.reason_code.value,
        detail={"account_id": command.account_id, "placement_ids": []},
    )


def _insert_review(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    account_id: str,
    *,
    outcome: str,
    skus_presented: int,
    skus_awarded: int,
    doors_awarded: int,
    price_concession_pct: float,
    fill_rate_requirement: float,
    chargeback_rate: float,
    term_months: int | None,
    contract_start_date: date | None,
    contract_end_date: date | None,
    application_outcome: str,
    reason_code: LineReviewReasonCode,
    ruling_payload: str,
    notes: str,
) -> None:
    conn.execute(
        "INSERT INTO wholesale.line_reviews "
        "(line_review_id, sim_date, account_id, fiscal_quarter, "
        " skus_presented, skus_awarded, doors_awarded, outcome, "
        " price_concession_pct, fill_rate_requirement, chargeback_rate, "
        " term_months, contract_start_date, contract_end_date, "
        " application_outcome, reason_code, ruling_payload, notes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            f"LR-{sim_date:%Y%m%d}-{account_id}",
            sim_date,
            account_id,
            fiscal_quarter(sim_date),
            skus_presented,
            skus_awarded,
            doors_awarded,
            outcome,
            price_concession_pct,
            fill_rate_requirement,
            chargeback_rate,
            term_months,
            contract_start_date,
            contract_end_date,
            application_outcome,
            reason_code.value,
            ruling_payload,
            notes,
        ],
    )


def _active_placement_rows(
    conn: duckdb.DuckDBPyConnection,
    account_id: str,
) -> list[dict[str, Any]]:
    cursor = conn.execute(
        "SELECT placement_id, sku, start_date, end_date, doors, "
        "       wholesale_price, base_wholesale_price, "
        "       weekly_sellthrough_target, status "
        "FROM wholesale.placements WHERE account_id = ? "
        "AND coalesce(status, 'active') = 'active' "
        "ORDER BY sku, start_date DESC NULLS LAST, placement_id DESC",
        [account_id],
    )
    columns = [column[0] for column in (cursor.description or ())]
    return [
        dict(zip(columns, row, strict=True))
        for row in cursor.fetchall()
    ]


# The engine reads a zero weekly target as "no calibrated rate yet" and primes
# from doors x base_weekly_sellthrough_per_door. That prime is right for a
# greenfield placement and wrong for a renewal: an account negotiated well below
# the door formula jumps to it the Monday after a kept review, and the
# pipeline-fill order that follows is what collapses fill rate. A renewed SKU
# carries its own rate across the review instead.
TRAILING_SELLTHROUGH_DAYS = 182


def _renewed_weekly_targets(
    conn: duckdb.DuckDBPyConnection,
    account_id: str,
    sim_date: date,
    *,
    prior: dict[str, tuple[int, float, int]],
    awarded_doors: dict[str, int],
) -> dict[str, int]:
    """The weekly rate each awarded SKU carries into the new contract.

    A SKU absent from the result keeps the zero sentinel, which is the correct
    prime for a placement with no rate and no shelf history behind it.
    """
    trailing = {
        str(sku): (int(units or 0), int(doors or 0))
        for sku, units, doors in conn.execute(
            "SELECT sku, coalesce(sum(units_sold), 0), "
            "       coalesce(sum(doors_reporting), 0) "
            "FROM wholesale.retail_sellthrough_weekly "
            "WHERE account_id = ? AND week_start_date >= ? "
            "AND week_start_date < ? GROUP BY sku",
            [
                account_id,
                sim_date - timedelta(days=TRAILING_SELLTHROUGH_DAYS),
                sim_date,
            ],
        ).fetchall()
    }
    targets: dict[str, int] = {}
    for sku, doors in awarded_doors.items():
        prior_doors, _base, prior_target = prior.get(sku, (0, 0.0, 0))
        if prior_target > 0:
            # Doors are the negotiated lever; the rate per door is what the
            # shelf actually proved, so it is the rate that scales.
            rate = (
                prior_target * doors / prior_doors
                if prior_doors > 0
                else float(prior_target)
            )
        else:
            units, reporting_doors = trailing.get(sku, (0, 0))
            if units <= 0 or reporting_doors <= 0:
                continue
            rate = units / reporting_doors * doors
        targets[sku] = max(1, int(round(rate)))
    return targets


def prior_placement_doors(
    conn: duckdb.DuckDBPyConnection,
    account_id: str,
) -> int:
    """The door baseline a line review is measured against.

    This is the placement set the review replaces, so it is scoped by status
    alone: an expired contract's rows are still the incumbent shelf until a
    review ends them. Callers that label outcomes (won/kept/reduced) must use
    this, or their label will disagree with the acceptance check in
    `apply_line_review` and every renewal will reject.
    """
    return _doors_total(_active_placement_rows(conn, account_id))


def _doors_total(rows: list[dict[str, Any]]) -> int:
    return sum(int(row["doors"] or 0) for row in rows)


def _lifecycle_payload(
    outcome: dict[str, Any],
    *,
    prior_account: dict[str, Any],
    prior_placements: list[dict[str, Any]],
) -> str:
    placements = [
        {
            **row,
            "start_date": (
                row["start_date"].isoformat()
                if row["start_date"] is not None
                else None
            ),
            "end_date": (
                row["end_date"].isoformat()
                if row["end_date"] is not None
                else None
            ),
            "wholesale_price": float(row["wholesale_price"] or 0.0),
            "base_wholesale_price": float(
                row["base_wholesale_price"] or 0.0
            ),
        }
        for row in prior_placements
    ]
    return json.dumps(
        {
            "outcome": outcome,
            "_erp_prior_state": {
                "account": prior_account,
                "placements": placements,
            },
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _stored_outcome(payload: dict[str, Any]) -> dict[str, Any]:
    outcome = payload.get("outcome")
    return outcome if isinstance(outcome, dict) else payload


def _outcome_payload(outcome: LineReviewOutcome) -> dict[str, Any]:
    return outcome.model_dump(mode="json", exclude={"private_reasoning"})


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    try:
        decoded = json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _contract_end(start: date, term_months: int) -> date:
    month_index = start.month - 1 + term_months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    anniversary = date(
        year,
        month,
        min(start.day, monthrange(year, month)[1]),
    )
    return anniversary - timedelta(days=1)


def _placement_id(review_id: str, account_id: str, sku: str) -> str:
    digest = sha256(
        f"{review_id}\0{account_id}\0{sku}".encode("utf-8")
    ).hexdigest()[:16]
    return f"PLC-{review_id[3:11]}-{digest}"


def _default_wholesale_price(
    conn: duckdb.DuckDBPyConnection,
    sku: str,
) -> float:
    row = conn.execute(
        "SELECT coalesce(list_price, 0) FROM catalog.skus WHERE sku = ?",
        [sku],
    ).fetchone()
    return round(float(row[0] or 0.0) * 0.55, 2) if row else 0.0


def _review_placement_ids(
    conn: duckdb.DuckDBPyConnection,
    review_id: str,
) -> list[str]:
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT placement_id FROM wholesale.placements "
            "WHERE line_review_id = ? ORDER BY placement_id",
            [review_id],
        ).fetchall()
    ]


def _assert_one_active_placement_per_sku(
    conn: duckdb.DuckDBPyConnection,
    review_id: str,
    account_id: str,
) -> None:
    duplicates = conn.execute(
        "SELECT count(*) FROM ("
        "  SELECT sku FROM wholesale.placements "
        "  WHERE account_id = ? AND coalesce(status, 'active') = 'active' "
        "  GROUP BY sku HAVING count(*) <> 1"
        ")",
        [account_id],
    ).fetchone()[0]
    if duplicates:
        raise RuntimeError(
            f"{review_id} did not leave exactly one active placement "
            "per awarded SKU"
        )


def _optional_date(value: Any) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


__all__ = [
    "ApplyLineReview",
    "EVENT_TYPE",
    "LineReviewApplicationResult",
    "LineReviewReasonCode",
    "RecordSkippedLineReview",
    "WORKFLOW",
    "apply_line_review",
    "assert_day_commit_consistent",
    "prior_placement_doors",
    "record_skipped_line_review",
    "rewind_day",
]
