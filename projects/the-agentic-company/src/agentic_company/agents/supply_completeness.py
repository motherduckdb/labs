"""Deterministic completeness contract for weekly replenishment reviews."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import duckdb

from agentic_company.agents import otb, supply_purchasing
from agentic_company.agents.schemas import ReplenishmentDisposition, SupplyPlan
from agentic_company.config import Settings
from agentic_company.engine import replenishment
from agentic_company.erp import audit


REVIEW_VERSION = 1


@dataclass(frozen=True)
class CandidateDisposition:
    candidate: replenishment.ReplenishmentCandidate
    outcome: str
    reason: str
    supported: bool
    covered_qty: int = 0


@dataclass(frozen=True)
class ReplenishmentReview:
    entries: tuple[CandidateDisposition, ...]
    unknown_disposition_skus: tuple[str, ...]
    duplicate_disposition_skus: tuple[str, ...]
    conflicting_skus: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return (
            all(entry.outcome != "missing" and entry.supported for entry in self.entries)
            and not self.duplicate_disposition_skus
            and not self.conflicting_skus
        )

    @property
    def missing_skus(self) -> tuple[str, ...]:
        return tuple(
            entry.candidate.sku
            for entry in self.entries
            if entry.outcome == "missing"
        )

    @property
    def unsupported(self) -> tuple[CandidateDisposition, ...]:
        return tuple(
            entry
            for entry in self.entries
            if entry.outcome != "missing" and not entry.supported
        )


def review(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    plan: SupplyPlan,
) -> ReplenishmentReview:
    candidates = replenishment.replenishment_candidates(conn, sim_date)
    candidate_by_sku = {candidate.sku: candidate for candidate in candidates}
    prepared, _skipped = supply_purchasing.prepare_purchases(
        conn, sim_date, plan
    )
    buys: dict[tuple[str, str], int] = {}
    for purchase in prepared:
        sku = purchase.purchase.sku.strip()
        key = (sku, purchase.supplier_id)
        buys[key] = buys.get(key, 0) + purchase.qty
    dispositions_by_sku: dict[str, list[ReplenishmentDisposition]] = {}
    for disposition in plan.replenishment_dispositions:
        dispositions_by_sku.setdefault(disposition.sku.strip(), []).append(
            disposition
        )

    unknown = tuple(sorted(set(dispositions_by_sku) - set(candidate_by_sku)))
    duplicates = tuple(
        sorted(
            sku
            for sku, dispositions in dispositions_by_sku.items()
            if sku in candidate_by_sku and len(dispositions) > 1
        )
    )
    conflicts = tuple(
        sorted(
            {sku for sku, _supplier_id in buys}
            & set(dispositions_by_sku)
            & set(candidate_by_sku)
        )
    )
    entries: list[CandidateDisposition] = []
    for candidate in candidates:
        covered_qty = buys.get(
            (candidate.sku, candidate.supplier_id or ""),
            0,
        )
        if covered_qty >= candidate.recommended_qty:
            entries.append(
                CandidateDisposition(
                    candidate,
                    "buy",
                    "purchase_order",
                    True,
                    covered_qty,
                )
            )
            continue
        if covered_qty > 0:
            entries.append(
                CandidateDisposition(
                    candidate,
                    "partial_buy",
                    "purchase_below_recommendation",
                    False,
                    covered_qty,
                )
            )
            continue
        dispositions = dispositions_by_sku.get(candidate.sku) or []
        if not dispositions:
            entries.append(CandidateDisposition(candidate, "missing", "missing", False))
            continue
        disposition = dispositions[0]
        supported = _reason_is_supported(
            conn,
            settings,
            sim_date,
            plan,
            candidate,
            str(disposition.reason),
        )
        entries.append(
            CandidateDisposition(
                candidate,
                str(disposition.action),
                str(disposition.reason),
                supported,
            )
        )
    return ReplenishmentReview(
        tuple(entries),
        unknown,
        duplicates,
        conflicts,
    )


def record_review_events(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    decision_id: str,
    result: ReplenishmentReview,
) -> None:
    """Persist one auditable outcome for every candidate in the review."""
    for entry in result.entries:
        candidate = entry.candidate
        audit.record_event(
            conn,
            event_id=(
                f"EVT-REPLENISHMENT-REVIEW-{sim_date:%Y%m%d}-{candidate.sku}"
            ),
            sim_date=sim_date,
            workflow="procure_to_pay",
            event_type="replenishment_review",
            actor_type="agent",
            actor_id="supply_chain",
            causation_type="decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="replenishment_candidate",
            document_id=candidate.sku,
            from_status="candidate",
            to_status=(
                entry.outcome
                if entry.outcome != "missing"
                else "mechanical_fallback"
            ),
            outcome=(
                "accepted"
                if entry.outcome != "missing" and entry.supported
                else "deferred"
            ),
            reason_code=(
                entry.reason
                if entry.outcome != "missing"
                else "incomplete_plan_fallback_enabled"
            ),
            detail={
                "position_units": candidate.position_units,
                "reorder_threshold_units": candidate.reorder_threshold_units,
                "target_position_units": candidate.target_position_units,
                "recommended_qty": candidate.recommended_qty,
                "covered_qty": entry.covered_qty,
                "supplier_id": candidate.supplier_id,
                "supplier_selection_reason": (
                    candidate.supplier_selection_reason
                ),
                "unit_cost": candidate.unit_cost,
                "supported": entry.supported,
                "review_complete": result.complete,
                "review_version": REVIEW_VERSION,
            },
        )


def _reason_is_supported(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    plan: SupplyPlan,
    candidate: replenishment.ReplenishmentCandidate,
    reason: str,
) -> bool:
    if reason == "accepted_service_risk":
        return True
    if reason == "supplier_unavailable":
        return candidate.supplier_id is None
    if reason == "forecast_override":
        return any(
            update.sku.strip() == candidate.sku
            for update in plan.reorder_point_updates
        )
    if reason == "capacity_unavailable":
        row = conn.execute(
            "SELECT binding FROM hr.department_load_daily "
            "WHERE department_id = 'DEPT-SUPPLYCHAIN' AND sim_date < ? "
            "ORDER BY sim_date DESC LIMIT 1",
            [sim_date],
        ).fetchone()
        return bool(row and row[0])
    if reason == "funding_unavailable":
        unit_cost_row = conn.execute(
            "SELECT unit_cost FROM catalog.skus WHERE sku = ?",
            [candidate.sku],
        ).fetchone()
        unit_cost = float(unit_cost_row[0] or 0.0) if unit_cost_row else 0.0
        landed = candidate.recommended_qty * (
            unit_cost + otb.freight_cost_per_unit(conn, sim_date, "ocean")
        )
        demand_backed_landed = (
            landed * candidate.demand_backed_qty / candidate.recommended_qty
            if candidate.recommended_qty
            else 0.0
        )
        speculative_landed = max(0.0, landed - demand_backed_landed)
        standard = otb.position(conn, settings, sim_date)
        recovery = otb.recovery_position(
            conn,
            sim_date,
            standard_budget=standard.budget,
        )
        available = standard.remaining
        if candidate.sku in recovery.sku_allowlist:
            available += recovery.remaining
        if speculative_landed > available + 0.005:
            return True
        available = otb.current_available_above_buffer(conn, sim_date)
        if available is None:
            return False
        return otb.purchase_exposure(
            conn,
            sim_date,
            candidate_landed=landed,
            demand_backed_landed=demand_backed_landed,
            available_liquidity=available,
            revenue_multiple=settings.purchasing.exposure_revenue_multiple,
            horizon_days=settings.purchasing.exposure_horizon_days,
        ).breached
    return False


__all__ = [
    "CandidateDisposition",
    "REVIEW_VERSION",
    "ReplenishmentReview",
    "review",
]
