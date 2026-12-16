"""DM-side opportunity materialization and acquisition-pipeline visibility."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.agents.dashboard_support import rows
from agentic_company.engine import backoffice_capacity
from agentic_company.erp import (
    account_prospect_integrity,
    account_prospects,
    audit,
)

# One outcome per automatic cadence evaluation. Hiring reads only the
# sales-capacity reason back, while the other reasons explain the pipeline's
# pacing to operators without becoming hiring evidence.
CADENCE_EVENT = "account_prospect_cadence"
CADENCE_OFFERED_REASON = "offered"
CADENCE_PIPELINE_REASON = "pipeline_occupied"
CADENCE_POST_WIN_REASON = "post_win_cooldown"
CADENCE_LAPSED_REASON = "lapsed_offer_retry_delay"
CADENCE_SUPPRESSED_REASON = "sales_capacity_unavailable"

# A prospect the cadence offers must be reconstructible from the day it was
# offered, so replaying a day produces the identical row rather than a second
# prospect. That rules out drawing doors or names from anything the day itself
# moves — the roster is fixed, and the only live state `_cadence_prospect` reads
# is which of these retailers already carry the line, which a rewind restores
# along with the win that put them there.
_CADENCE_ROSTER = (
    (
        "Harborline Grocers",
        "grocery",
        240,
        "Filling an outdoor gap a regional brand left when it pulled out.",
    ),
    (
        "Cedarpoint Outfitters",
        "specialty",
        90,
        "Wants a line the shops around them do not already carry.",
    ),
    (
        "Vantage Club",
        "club",
        200,
        "Testing one hero SKU on a seasonal pallet program.",
    ),
    (
        "Halstead & Co.",
        "department",
        120,
        "Rebuilding the floor after a planogram reset.",
    ),
    (
        "Northbay Direct",
        "ecommerce",
        60,
        "A dropship pilot with no shelf commitment behind it.",
    ),
    (
        "Ridgeway Mart",
        "mass",
        320,
        "Aggressive on price, but the doors are real.",
    ),
)


@dataclass(frozen=True)
class _CadenceBlocker:
    reason_code: str
    prospect_id: str
    prospect_status: str
    blocking_date: date
    eligible_date: date


def materialize_opportunity(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    event: Any,
    event_id: str,
) -> None:
    """Convert one typed DM opportunity into an ERP-owned prospect."""
    if event.event_type != "account_opportunity":
        return
    index = event_id.rsplit("-", 1)[-1]
    account_prospects.offer_prospect(
        conn,
        account_prospects.OfferProspect(
            prospect_id=f"PRO-{sim_date:%Y%m%d}-{index}",
            sim_date=sim_date,
            name=event.prospect_name,
            account_type=event.account_type,
            doors_hint=event.doors_hint,
            buyer_intent=event.buyer_intent,
            duration_days=event.duration_days,
            causation_id=event_id,
        ),
    )


def run_prospect_cadence(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> account_prospects.ProspectResult | None:
    """Put a retail prospect in front of Sales when nothing else has.

    New accounts only ever reached the pipeline through a DM `account_opportunity`
    boon, which is discretionary and may never fire — leaving Sales with no way
    to grow the book no matter how much spare coverage it had. This is the floor
    under that: an empty pipeline plus a lapsed cooldown plus a whole spare Sales
    head produces one prospect. The DM path stays as the richer bonus source, so
    this runs after the DM's turn and defers to anything it opened.

    Every evaluation records one deterministic event. That makes an empty
    pipeline distinguishable from a cadence held by an open prospect, a won or
    lapsed-opportunity cooldown, or missing Sales coverage.
    """
    if _cadence_event_exists(conn, sim_date):
        return None
    capacity = backoffice_capacity.sales_capacity_for(conn, sim_date)
    open_prospect = _open_prospect(conn, sim_date)
    if open_prospect is not None:
        _record_cadence_event(
            conn,
            sim_date,
            outcome="skipped",
            reason_code=CADENCE_PIPELINE_REASON,
            from_status="pipeline_open",
            to_status=str(open_prospect[1]),
            capacity=capacity,
            blocking_prospect_id=str(open_prospect[0]),
            blocking_prospect_status=str(open_prospect[1]),
            blocking_date=open_prospect[2],
        )
        return None

    cooldown_days = account_prospects.effective_cooldown_days(conn, sim_date)
    blocker = _cooldown_blocker(conn, sim_date, cooldown_days)
    if blocker is not None:
        _record_cadence_event(
            conn,
            sim_date,
            outcome="skipped",
            reason_code=blocker.reason_code,
            from_status="pipeline_empty",
            to_status="suppressed",
            capacity=capacity,
            blocking_prospect_id=blocker.prospect_id,
            blocking_prospect_status=blocker.prospect_status,
            blocking_date=blocker.blocking_date,
            cooldown_days=cooldown_days,
            eligible_date=blocker.eligible_date,
        )
        return None
    if capacity.whole_spare_heads < 1:
        _record_cadence_event(
            conn,
            sim_date,
            outcome="skipped",
            reason_code=CADENCE_SUPPRESSED_REASON,
            from_status="pipeline_empty",
            to_status="suppressed",
            capacity=capacity,
        )
        return None

    name, account_type, doors_hint, buyer_intent = _cadence_prospect(
        conn, sim_date
    )
    result = account_prospects.offer_prospect(
        conn,
        account_prospects.OfferProspect(
            prospect_id=f"PRO-CADENCE-{sim_date:%Y%m%d}",
            sim_date=sim_date,
            name=name,
            account_type=account_type,
            doors_hint=doors_hint,
            buyer_intent=buyer_intent,
            duration_days=account_prospects.DEFAULT_OFFER_DAYS,
            causation_id=f"CADENCE-ACCOUNT-PROSPECT-{sim_date:%Y%m%d}",
        ),
    )
    _record_cadence_event(
        conn,
        sim_date,
        outcome="accepted" if result.applied else "rejected",
        reason_code=(
            CADENCE_OFFERED_REASON if result.applied else result.reason_code.value
        ),
        from_status="pipeline_empty",
        to_status="offered" if result.applied else "rejected",
        capacity=capacity,
        created_prospect_id=result.prospect_id if result.applied else None,
    )
    return result


def _record_cadence_event(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    outcome: str,
    reason_code: str,
    from_status: str,
    to_status: str,
    capacity: backoffice_capacity.SalesCapacityState,
    blocking_prospect_id: str | None = None,
    blocking_prospect_status: str | None = None,
    blocking_date: date | None = None,
    cooldown_days: int | None = None,
    eligible_date: date | None = None,
    created_prospect_id: str | None = None,
) -> None:
    """Record exactly why the automatic prospect cadence did or did not fire."""
    cadence_id = f"CADENCE-ACCOUNT-PROSPECT-{sim_date:%Y%m%d}"
    detail = {
        "sales_headcount": capacity.headcount,
        "sales_workload": round(capacity.workload, 4),
        "sales_capacity": round(capacity.capacity, 4),
        "whole_spare_heads": capacity.whole_spare_heads,
    }
    optional = {
        "blocking_prospect_id": blocking_prospect_id,
        "blocking_prospect_status": blocking_prospect_status,
        "blocking_date": blocking_date,
        "cooldown_days": cooldown_days,
        "eligible_date": eligible_date,
        "next_cadence_date": (
            _next_monday(eligible_date) if eligible_date is not None else None
        ),
        "created_prospect_id": created_prospect_id,
    }
    detail.update(
        {key: value for key, value in optional.items() if value is not None}
    )
    audit.record_event(
        conn,
        event_id=f"EVT-ACCOUNT-CADENCE-{sim_date:%Y%m%d}",
        sim_date=sim_date,
        workflow=account_prospect_integrity.WORKFLOW,
        event_type=CADENCE_EVENT,
        actor_type="system",
        actor_id="account_cadence",
        causation_type="policy",
        causation_id=cadence_id,
        correlation_id=cadence_id,
        document_type="account_prospect_cadence",
        document_id=f"account_cadence:{sim_date:%Y%m%d}",
        from_status=from_status,
        to_status=to_status,
        outcome=outcome,
        reason_code=reason_code,
        detail=detail,
    )


def suppressed_cadences_since(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    days: int,
) -> int:
    """How many cadences a missing Sales head has silenced in a window."""
    return int(
        conn.execute(
            "SELECT count(DISTINCT sim_date) FROM workflow.events "
            "WHERE event_type = ? AND reason_code = ? "
            "AND sim_date <= ? AND sim_date > ?",
            [
                CADENCE_EVENT,
                CADENCE_SUPPRESSED_REASON,
                sim_date,
                sim_date - timedelta(days=days),
            ],
        ).fetchone()[0]
    )


def _cadence_event_exists(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM workflow.events WHERE event_id = ?",
            [f"EVT-ACCOUNT-CADENCE-{sim_date:%Y%m%d}"],
        ).fetchone()
    )


def _open_prospect(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> tuple[str, str, date] | None:
    return conn.execute(
        "SELECT prospect_id, status, expiry_date "
        "FROM wholesale.account_prospects "
        "WHERE status IN ('offered', 'pursuing') AND expiry_date >= ? "
        "ORDER BY expiry_date, prospect_id LIMIT 1",
        [sim_date],
    ).fetchone()


def _cooldown_blocker(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    cooldown_days: int,
) -> _CadenceBlocker | None:
    """Return the latest active pacing clock; declined pitches create none."""
    candidates: list[_CadenceBlocker] = []
    win_until = account_prospects.cooldown_until(conn, sim_date)
    if win_until is not None and sim_date < win_until:
        latest_win = conn.execute(
            "SELECT prospect_id, decided_date "
            "FROM wholesale.account_prospects "
            "WHERE status = 'won' AND decided_date IS NOT NULL "
            "ORDER BY decided_date DESC, prospect_id DESC LIMIT 1"
        ).fetchone()
        if latest_win is not None:
            candidates.append(
                _CadenceBlocker(
                    reason_code=CADENCE_POST_WIN_REASON,
                    prospect_id=str(latest_win[0]),
                    prospect_status="won",
                    blocking_date=latest_win[1],
                    eligible_date=win_until,
                )
            )

    lapsed = conn.execute(
        "SELECT prospect_id, status, expiry_date "
        "FROM wholesale.account_prospects "
        "WHERE status IN ('offered', 'pursuing') AND expiry_date < ? "
        "ORDER BY expiry_date DESC, prospect_id DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if lapsed is not None:
        eligible = lapsed[2] + timedelta(days=cooldown_days)
        if sim_date < eligible:
            candidates.append(
                _CadenceBlocker(
                    reason_code=CADENCE_LAPSED_REASON,
                    prospect_id=str(lapsed[0]),
                    prospect_status=str(lapsed[1]),
                    blocking_date=lapsed[2],
                    eligible_date=eligible,
                )
            )
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (item.eligible_date, item.reason_code, item.prospect_id),
    )


def _next_monday(day: date) -> date:
    return day + timedelta(days=(7 - day.weekday()) % 7)


def _cadence_prospect(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> tuple[str, str, int, str]:
    """This cadence's prospect: one the company does not already sell to.

    A retailer that signed is not an opportunity, and offering it again would let
    the same doors be counted as growth twice — `apply_account_pitch` mints a
    fresh `account_id` for every win and nothing about the name is unique. The
    date picks where in the roster to start; the roster is then walked in order
    until an identity turns up that no live prospect or account is already using,
    which keeps the answer a function of the day and the book rather than of the
    hash alone.

    Once every retailer on the roster carries the line, a further offer is a
    separate banner of one of them — its own contract and its own doors — rather
    than the same storefront a second time.
    """
    taken = _committed_account_names(conn, sim_date)
    digest = sha256(f"account-cadence-{sim_date.isoformat()}".encode()).digest()
    offset = digest[0] % len(_CADENCE_ROSTER)
    for step in range(len(_CADENCE_ROSTER)):
        entry = _CADENCE_ROSTER[(offset + step) % len(_CADENCE_ROSTER)]
        if _identity(entry[0]) not in taken:
            return entry
    name, account_type, doors_hint, buyer_intent = _CADENCE_ROSTER[offset]
    banner = 2
    while _identity(f"{name} Banner {banner}") in taken:
        banner += 1
    return f"{name} Banner {banner}", account_type, doors_hint, buyer_intent


def _identity(name: str) -> str:
    """The comparable form of an account name — it is the only identity there is."""
    return " ".join(name.split()).casefold()


def _committed_account_names(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> set[str]:
    """Every retailer the company has won or is currently in front of.

    Won prospects and retail accounts overlap heavily, but neither contains the
    other: a won prospect whose account creation was rejected downstream still
    spent the opportunity, and an account in the opening book has no prospect
    behind it at all.

    Declined and lapsed prospects are deliberately absent. A buyer who said no,
    or one whose offer ran out before Sales got to it, is a retailer the cadence
    may legitimately put in front of Sales again.
    """
    rows = conn.execute(
        "SELECT name FROM wholesale.account_prospects "
        "WHERE status = 'won' "
        "   OR (status IN ('offered', 'pursuing') AND expiry_date >= ?) "
        "UNION SELECT name FROM wholesale.retail_accounts",
        [sim_date],
    ).fetchall()
    return {_identity(str(name)) for (name,) in rows if name is not None}


def reset_opportunities(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    account_prospects.reset_offers(conn, sim_date)
    conn.execute(
        "DELETE FROM workflow.events WHERE sim_date = ? AND event_type = ?",
        [sim_date, CADENCE_EVENT],
    )


def render_dm_pipeline(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[str]:
    """Render DM-visible capacity, cooldown, pipeline, and rejection feedback."""
    pipeline = rows(
        conn,
        """
        SELECT prospect_id, name, account_type, doors_hint, offered_date,
               expiry_date, status
        FROM wholesale.account_prospects
        WHERE status IN ('offered', 'pursuing', 'won')
        ORDER BY offered_date DESC, prospect_id DESC
        LIMIT 8
        """,
    )
    capacity = backoffice_capacity.sales_capacity_for(conn, sim_date)
    cooldown_days = account_prospects.effective_cooldown_days(
        conn, sim_date
    )
    cooldown = account_prospects.cooldown_until(conn, sim_date)
    latest_rejection = conn.execute(
        "SELECT sim_date, reason_code FROM workflow.events "
        "WHERE event_type = 'account_prospect_offer' "
        "AND outcome = 'rejected' AND sim_date < ? "
        "ORDER BY sim_date DESC, created_at DESC, event_id DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    latest_cadence = conn.execute(
        "SELECT sim_date, reason_code, "
        "       json_extract_string(detail, '$.next_cadence_date'), "
        "       json_extract_string(detail, '$.blocking_prospect_id') "
        "FROM workflow.events WHERE event_type = ? AND sim_date < ? "
        "ORDER BY sim_date DESC, created_at DESC, event_id DESC LIMIT 1",
        [CADENCE_EVENT, sim_date],
    ).fetchone()
    won_this_year = int(
        conn.execute(
            "SELECT count(*) FROM wholesale.account_prospects "
            "WHERE status = 'won' AND year(decided_date) = ?",
            [sim_date.year],
        ).fetchone()[0]
    )

    lines = [
        "",
        "## Account pipeline",
        (
            f"- Sales coverage as of {capacity.as_of_date} "
            f"({capacity.source}): {capacity.headcount} heads, "
            f"load {capacity.workload:.2f} / capacity "
            f"{capacity.capacity:.2f} ({capacity.utilization_pct:.1%}), "
            f"{capacity.whole_spare_heads} whole spare head(s)."
        ),
        (
            "- Sales is overloaded; the ERP rejects account opportunities and "
            "pursuits as sales_capacity_unavailable."
            if capacity.binding
            else (
                f"- Effective post-win cooldown is {cooldown_days} days at "
                "current Sales coverage."
            )
        ),
        (
            f"- Post-win cooldown runs through {cooldown}."
            if cooldown is not None and sim_date < cooldown
            else "- No post-win account-acquisition cooldown is active."
        ),
        f"- Accounts won this year: {won_this_year}.",
    ]
    if latest_rejection:
        lines.append(
            f"- Latest rejected opportunity: {latest_rejection[0]} / "
            f"{latest_rejection[1]}."
        )
    if latest_cadence:
        next_cadence = (
            f", next cadence {latest_cadence[2]}" if latest_cadence[2] else ""
        )
        blocker = (
            f", blocker {latest_cadence[3]}" if latest_cadence[3] else ""
        )
        lines.append(
            f"- Latest automatic prospect cadence: {latest_cadence[0]} / "
            f"{latest_cadence[1]}{blocker}{next_cadence}."
        )
    if pipeline:
        lines.extend(
            f"- {prospect['prospect_id']} {prospect['name']} "
            f"({prospect['account_type']}): {prospect['status']}, "
            f"{int(prospect['doors_hint'] or 0):,}-door hint, "
            f"offered {prospect['offered_date']}, "
            f"expires {prospect['expiry_date']}."
            for prospect in pipeline
        )
    else:
        lines.append("- No offered or pursuing retail account prospect.")
    return lines


__all__ = [
    "CADENCE_EVENT",
    "CADENCE_LAPSED_REASON",
    "CADENCE_OFFERED_REASON",
    "CADENCE_PIPELINE_REASON",
    "CADENCE_POST_WIN_REASON",
    "CADENCE_SUPPRESSED_REASON",
    "materialize_opportunity",
    "render_dm_pipeline",
    "reset_opportunities",
    "run_prospect_cadence",
    "suppressed_cadences_since",
]
