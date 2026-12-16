"""Deterministic, read-only checks for cross-functional agent plans.

The preflight runs after an agent has produced a typed draft and before its
applier mutates ERP state.  It is deliberately a diagnostic layer: it never
changes a plan, consumes a budget, creates a document, or silently substitutes
an "optimal" action.  A caller may use :func:`preflight_with_repair` to offer
the affected role one bounded repair turn and then re-run the exact checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Mapping, TypeVar

import duckdb
from pydantic import BaseModel

from agentic_company.agents import (
    capital_gate,
    growth_preflight,
    otb,
    supply_purchasing,
)
from agentic_company.agents.preflight_models import PreflightDiagnostic
from agentic_company.agents.schemas import (
    FinancePlan,
    FinancePolicyPlan,
    FinanceRulingPlan,
    MarketingPlan,
    ProductPlan,
    SalesPlan,
    SupplyPlan,
    WarehousePlan,
)
from agentic_company.config import Settings
from agentic_company.erp.procure_to_pay_catalog_policy import catalog_reason
from agentic_company.state import append_run_log


M = TypeVar("M", bound=BaseModel)


@dataclass(frozen=True)
class PreflightResult:
    """The complete result for one draft (or a coordinated set of drafts)."""

    sim_date: date
    role: str
    diagnostics: tuple[PreflightDiagnostic, ...] = ()
    repair_attempted: bool = False

    @property
    def material(self) -> tuple[PreflightDiagnostic, ...]:
        return tuple(item for item in self.diagnostics if item.material)

    @property
    def has_material(self) -> bool:
        return bool(self.material)

    @property
    def ok(self) -> bool:
        return not self.has_material

    def as_dict(self) -> dict[str, Any]:
        return {
            "sim_date": self.sim_date.isoformat(),
            "role": self.role,
            "repair_attempted": self.repair_attempted,
            "diagnostics": [item.as_dict() for item in self.diagnostics],
        }


class PreflightRepairError(RuntimeError):
    """Raised when one bounded repair still leaves a material contradiction."""

    def __init__(self, result: PreflightResult):
        self.result = result
        summary = "; ".join(
            f"{item.code}: {item.subject}" for item in result.material
        )
        super().__init__(
            f"{result.role} plan failed deterministic preflight after one repair "
            f"turn: {summary}"
        )


class PreflightOwnershipError(RuntimeError):
    """Raised when a role-local check blocks on another role's fields."""


def _assert_material_diagnostics_are_owned(
    role: str,
    diagnostics: list[PreflightDiagnostic],
) -> None:
    if role == "company":
        return
    foreign = [
        item for item in diagnostics
        if item.material and item.role != role
    ]
    if not foreign:
        return
    summary = "; ".join(
        f"{item.code}: {item.role}:{item.subject}" for item in foreign
    )
    raise PreflightOwnershipError(
        f"{role} preflight contains material diagnostics owned by another "
        f"role: {summary}"
    )


def preflight_plan(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    role: str,
    plan: BaseModel,
) -> PreflightResult:
    """Check one typed draft against authoritative state without mutating it."""
    diagnostics: list[PreflightDiagnostic] = []
    if role == "supply_chain" and isinstance(plan, SupplyPlan):
        diagnostics.extend(_supply_checks(conn, settings, sim_date, plan))
    elif role == "marketing" and isinstance(plan, MarketingPlan):
        diagnostics.extend(_marketing_checks(conn, sim_date, plan))
    elif role == "sales" and isinstance(plan, SalesPlan):
        diagnostics.extend(_sales_checks(conn, sim_date, plan))
    elif role == "product" and isinstance(plan, ProductPlan):
        diagnostics.extend(growth_preflight.product_checks(conn, sim_date, plan))
    elif role == "warehouse" and isinstance(plan, WarehousePlan):
        diagnostics.extend(_warehouse_checks(conn, sim_date, plan))
    elif role == "finance" and isinstance(
        plan, (FinancePlan, FinancePolicyPlan, FinanceRulingPlan)
    ):
        diagnostics.extend(_finance_checks(conn, settings, sim_date, plan))
    _assert_material_diagnostics_are_owned(role, diagnostics)
    return PreflightResult(sim_date, role, tuple(diagnostics))


def preflight_plans(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    plans: Mapping[str, BaseModel],
    *,
    context_plans: Mapping[str, BaseModel] | None = None,
) -> PreflightResult:
    """Check drafts together, optionally against already-published context.

    ``context_plans`` participates only in cross-plan checks. Its role-local
    diagnostics are not replayed because that plan has already been authored
    and its owner is not the role currently repairing the draft set.
    """
    diagnostics: list[PreflightDiagnostic] = []
    all_plans = {**(context_plans or {}), **plans}
    has_supply_context = isinstance(
        all_plans.get("supply_chain"),
        SupplyPlan,
    )
    for role, plan in plans.items():
        role_diagnostics = preflight_plan(
            conn,
            settings,
            sim_date,
            role,
            plan,
        ).diagnostics
        if role == "sales" and has_supply_context:
            role_diagnostics = tuple(
                item
                for item in role_diagnostics
                if item.code != "commitment_exceeds_supply"
            )
        diagnostics.extend(role_diagnostics)
    supply = all_plans.get("supply_chain")
    sales = all_plans.get("sales")
    if isinstance(supply, SupplyPlan) and isinstance(sales, SalesPlan):
        diagnostics.extend(_sales_supply_checks(conn, sim_date, sales, supply))
    # A coordinated result names the affected owners while retaining one
    # bounded repair decision at the orchestration layer.
    return PreflightResult(sim_date, "company", tuple(diagnostics))


def preflight_with_repair(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    role: str,
    plan: M,
    repair: Callable[[PreflightResult], M] | None = None,
) -> tuple[M, PreflightResult]:
    """Run preflight and invoke a targeted repair callback at most once.

    ``repair`` receives only deterministic diagnostics.  It must return a new
    typed plan; no ERP action is applied between the two checks.  A second
    material failure raises :class:`PreflightRepairError`, allowing the caller
    to record a rejected draft and continue with the role's previous levers (or
    stop according to its existing error policy).
    """
    first = preflight_plan(conn, settings, sim_date, role, plan)
    if not first.has_material or repair is None:
        return plan, first
    repaired = repair(first)
    second = preflight_plan(conn, settings, sim_date, role, repaired)
    second = PreflightResult(
        second.sim_date,
        second.role,
        second.diagnostics,
        repair_attempted=True,
    )
    if second.has_material:
        raise PreflightRepairError(second)
    return repaired, second


def record_preflight(
    conn: duckdb.DuckDBPyConnection,
    result: PreflightResult,
    *,
    decision_id: str | None = None,
) -> list[str]:
    """Persist diagnostics in the run log for replay and evaluation.

    ``sim.run_log`` is intentionally used instead of the public workflow ledger:
    preflight evidence includes draft details and is ground-truth operational
    telemetry, not a business outcome that should be published as an ERP event.
    """
    ids: list[str] = []
    for diagnostic in result.diagnostics:
        detail = {
            "decision_id": decision_id,
            "diagnostic": diagnostic.as_dict(),
            "repair_attempted": result.repair_attempted,
        }
        ids.append(
            append_run_log(
                conn,
                result.sim_date,
                "ERROR" if diagnostic.material else "INFO",
                f"agents.preflight.{result.role}",
                diagnostic.message,
                detail,
            )
        )
    return ids


def _supply_checks(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    plan: SupplyPlan,
) -> list[PreflightDiagnostic]:
    checks = growth_preflight.supply_checks(conn, settings, sim_date, plan)
    standard = otb.position(conn, settings, sim_date)
    recovery = otb.recovery_position(
        conn, sim_date, standard_budget=standard.budget
    )
    for index, purchase in enumerate(plan.purchase_orders):
        subject = f"{purchase.sku}:{index}"
        supplier_id = purchase.supplier_id.strip()
        reason = catalog_reason(conn, purchase.sku, supplier_id, sim_date)
        if reason is None:
            continue
        code = reason.value
        if code == "unknown_sku":
            message = f"purchase names unknown SKU {purchase.sku!r}"
            remediation = (
                "Remove the purchase or copy an exact active SKU from the briefing."
            )
        elif code == "inactive_sku":
            message = f"purchase names inactive SKU {purchase.sku!r}"
            remediation = "Remove the purchase or use an exact active SKU."
        elif code == "unknown_supplier":
            message = (
                f"purchase names unknown supplier {purchase.supplier_id!r}"
            )
            remediation = "Use an exact active supplier id from the briefing."
        elif code == "inactive_supplier":
            message = (
                f"purchase names inactive supplier {purchase.supplier_id!r}"
            )
            remediation = "Use an exact active supplier id from the briefing."
        else:
            message = (
                f"purchase cannot use supplier {purchase.supplier_id!r} "
                f"for SKU {purchase.sku!r}: {code}"
            )
            remediation = (
                "Use the SKU primary or an active supplier with current "
                "catalog terms from the briefing."
            )
        checks.append(
            PreflightDiagnostic(
                code,
                "supply_chain",
                "material",
                subject,
                message,
                remediation=remediation,
            )
        )
    prepared, _skipped = supply_purchasing.prepare_purchases(
        conn,
        sim_date,
        plan,
    )
    planned_landed = sum(item.landed for item in prepared)
    routing_candidates = [item.routing_candidate for item in prepared]
    routing_subjects = [
        f"{item.purchase.sku}:{item.index}" for item in prepared
    ]
    for item in prepared:
        if item.purchase.needed_by is not None:
            transit = otb.freight_transit_days(conn, sim_date, item.mode)
            arrival = sim_date + timedelta(days=transit)
            if arrival > item.purchase.needed_by:
                checks.append(
                    PreflightDiagnostic(
                        "arrival_misses_needed_by",
                        "supply_chain",
                        "material",
                        f"{item.purchase.sku}:{item.index}",
                        (
                            f"{item.purchase.sku} arrives {arrival} after "
                            f"needed_by {item.purchase.needed_by}"
                        ),
                        evidence={
                            "arrival": arrival.isoformat(),
                            "needed_by": (
                                item.purchase.needed_by.isoformat()
                            ),
                            "freight": item.mode,
                        },
                        remediation="Use a feasible freight mode/date or record a late-arrival exception.",
                    )
                )

    cash_exposure_headroom = otb.purchase_exposure_headroom(
        conn,
        settings,
        sim_date,
        revenue_multiple=settings.purchasing.exposure_revenue_multiple,
    )
    liquidity_exposure_headroom = otb.purchase_exposure_headroom(
        conn,
        settings,
        sim_date,
        revenue_multiple=None,
    )
    routings = otb.route_batch(
        settings=settings,
        candidates=routing_candidates,
        remaining=standard.remaining,
        recovery=recovery,
        band_remaining=standard.band_remaining,
        cash_exposure_headroom=cash_exposure_headroom,
        liquidity_exposure_headroom=liquidity_exposure_headroom,
    )
    auto_release_landed = sum(
        candidate.landed
        for candidate, routing in zip(
            routing_candidates,
            routings,
            strict=True,
        )
        if routing.request_type
        in {otb.DEMAND_BACKED, otb.WITHIN_OTB, otb.RECOVERY_OTB}
    )
    auto_release_speculative = sum(
        candidate.speculative_landed
        for candidate, routing in zip(
            routing_candidates,
            routings,
            strict=True,
        )
        if routing.request_type
        in {otb.DEMAND_BACKED, otb.WITHIN_OTB, otb.RECOVERY_OTB}
    )
    auto_release_subjects = [
        subject
        for subject, routing in zip(routing_subjects, routings, strict=True)
        if routing.request_type
        in {otb.DEMAND_BACKED, otb.WITHIN_OTB, otb.RECOVERY_OTB}
    ]
    for subject, candidate, routing in zip(
        routing_subjects,
        routing_candidates,
        routings,
        strict=True,
    ):
        if routing.request_type in {
            otb.DEMAND_BACKED,
            otb.WITHIN_OTB,
            otb.RECOVERY_OTB,
        }:
            continue
        checks.append(
            PreflightDiagnostic(
                "purchase_unfunded",
                "supply_chain",
                "warning",
                subject,
                (
                    f"landed cost ${candidate.landed:,.2f} routes to "
                    f"Finance for {candidate.sku}"
                ),
                evidence={
                    "landed": round(candidate.landed, 2),
                    "standard_remaining": round(standard.remaining, 2),
                    "recovery_remaining": round(recovery.remaining, 2),
                    "recovery_allowed": (
                        candidate.sku in recovery.sku_allowlist
                    ),
                    "request_type": routing.request_type,
                },
                remediation="Reduce it, use an allowed recovery envelope, or leave the exact exception for the Finance ruling pass.",
            )
        )
    # Route-level checks use the same binding pair as release-time exposure
    # decisions.  Ordinary candidates charge speculative landed cost to the
    # revenue ledger; every candidate charges full landed cost to liquidity.

    if auto_release_landed > 0:
        available_liquidity = otb.current_available_above_buffer(
            conn,
            sim_date,
        )
        if available_liquidity is not None:
            exposure = otb.purchase_exposure(
                conn,
                sim_date,
                candidate_landed=auto_release_landed,
                demand_backed_landed=max(
                    0.0,
                    auto_release_landed - auto_release_speculative,
                ),
                available_liquidity=available_liquidity,
                revenue_multiple=None,
                horizon_days=settings.purchasing.exposure_horizon_days,
            )
            if exposure.breached:
                binding_total = exposure.breach_total
                binding_ceiling = exposure.breach_ceiling
                existing_exposure = max(
                    0.0,
                    binding_total - exposure.breach_candidate_landed,
                )
                auto_release_headroom = max(
                    0.0,
                    binding_ceiling - existing_exposure,
                )
                checks.append(
                    PreflightDiagnostic(
                        "cash_exposure_breach",
                        "supply_chain",
                        "material",
                        "purchase_batch",
                        "the automatically cleared purchase batch breaches the release exposure ceiling",
                        evidence={
                            "candidate_landed": round(auto_release_landed, 2),
                            "candidate_speculative_landed": round(
                                auto_release_speculative,
                                2,
                            ),
                            "auto_release_subjects": auto_release_subjects,
                            "auto_release_headroom": round(
                                auto_release_headroom,
                                2,
                            ),
                            "planned_landed": round(planned_landed, 2),
                            "finance_routed_landed": round(
                                planned_landed - auto_release_landed,
                                2,
                            ),
                            "aggregate_exposure": round(exposure.aggregate_exposure, 2),
                            "liquidity_exposure": round(
                                exposure.liquidity_exposure
                                if exposure.liquidity_exposure is not None
                                else exposure.aggregate_exposure,
                                2,
                            ),
                            "revenue_ceiling": (
                                round(exposure.revenue_ceiling, 2)
                                if exposure.revenue_ceiling is not None
                                else None
                            ),
                            "liquidity_ceiling": round(
                                exposure.liquidity_ceiling,
                                2,
                            ),
                            "breach_total": round(binding_total, 2),
                            "breach_ceiling": round(binding_ceiling, 2),
                            "ceiling": round(binding_ceiling, 2),
                        },
                        remediation=(
                            "Recovery OTB does not override the cash exposure "
                            "ceiling. Remove every automatically cleared buy "
                            "listed in evidence when auto_release_headroom is "
                            "zero; otherwise reduce their combined landed cost "
                            "to that headroom. "
                            "Finance-routed requests receive exact ids for a "
                            "typed exposure override in the ruling pass."
                        ),
                    )
                )
    return checks


def _finance_checks(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    plan: FinancePlan | FinancePolicyPlan | FinanceRulingPlan,
) -> list[PreflightDiagnostic]:
    checks: list[PreflightDiagnostic] = []
    checks.extend(_financing_need_checks(conn, sim_date, plan))
    recovery = getattr(plan, "recovery_otb", None)
    if recovery is None:
        return checks
    skus = _sku_rows(conn)
    terms = otb.sku_minimum_buy(conn, recovery.sku_allowlist, sim_date)
    for sku in recovery.sku_allowlist:
        if skus.get(sku) is None:
            checks.append(
                PreflightDiagnostic(
                    "recovery_unknown_sku",
                    "finance",
                    "material",
                    sku,
                    f"recovery allowlist names unknown SKU {sku!r}",
                    remediation="Copy exact active SKU ids into the recovery allowlist.",
                )
            )
            continue
        info = terms.get(sku)
        if info is None:
            continue
        minimum_landed = float(info["minimum_buy"])
        if recovery.amount < minimum_landed:
            checks.append(
                PreflightDiagnostic(
                    "recovery_below_moq",
                    "finance",
                    "material",
                    sku,
                    f"recovery envelope ${recovery.amount:,.2f} is below {sku}'s ${minimum_landed:,.2f} MOQ",
                    evidence={
                        "minimum_landed": round(minimum_landed, 2),
                        "moq_units": int(info["moq_units"]),
                    },
                    remediation="Fund at least one allowed MOQ or remove the SKU from the allowlist.",
                )
            )
    return checks


def _financing_need_checks(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: FinancePlan | FinancePolicyPlan | FinanceRulingPlan,
) -> list[PreflightDiagnostic]:
    """Flag a financing ask made while liquidity is far above the need.

    A warning, not a material contradiction: raising early can be the right call
    and Finance is allowed to make it. What it may not do is make it silently —
    the ask is screened out of the negotiation unless the plan says what the
    money funds, and this is where that becomes visible before the screen bites.
    """
    checks: list[PreflightDiagnostic] = []
    for field_name, subject in (
        ("loan_request", "loan_request"),
        ("capital_raise_request", "capital_raise_request"),
    ):
        request = getattr(plan, field_name, None)
        if request is None:
            continue
        screen = capital_gate.screen_raise(
            conn,
            sim_date,
            justification=getattr(
                request, "surplus_liquidity_justification", ""
            ),
        )
        if not screen.far_above_need:
            continue
        amount = float(getattr(request, "amount", 0.0) or 0.0)
        checks.append(
            PreflightDiagnostic(
                "financing_request_above_need",
                "finance",
                "warning",
                subject,
                (
                    f"${amount:,.0f} {subject.replace('_', ' ')} — "
                    f"{screen.message}"
                ),
                evidence={**screen.evidence, "amount": round(amount, 2)},
                remediation=(
                    "Drop the ask, size it to the gap it funds, or name the "
                    "dated obligation it covers in "
                    "surplus_liquidity_justification."
                ),
            )
        )
    return checks


def _marketing_checks(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: MarketingPlan,
) -> list[PreflightDiagnostic]:
    checks = growth_preflight.marketing_checks(conn, sim_date, plan)
    snapshot = _latest_snapshot_date(conn, sim_date)
    if snapshot is None:
        return checks
    available = {
        row[0]: int(row[1] or 0)
        for row in conn.execute(
            "SELECT sku, available_units FROM ops.inventory_snapshots WHERE sim_date = ?",
            [snapshot],
        ).fetchall()
    }
    for index, promo in enumerate(plan.promos):
        for sku in promo.sku_scope:
            if sku in available and available[sku] <= 0:
                checks.append(
                    PreflightDiagnostic(
                        "promotion_unavailable_inventory",
                        "marketing",
                        "material",
                        f"promo:{index}:{sku}",
                        f"promotion {promo.promo_code or index} targets unavailable inventory {sku}",
                        evidence={"available_units": available[sku], "snapshot_date": str(snapshot)},
                        remediation="Narrow the promotion to available SKUs or explicitly defer it.",
                    )
                )
    return checks


def _sales_checks(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: SalesPlan,
) -> list[PreflightDiagnostic]:
    checks = [
        PreflightDiagnostic(
            "sales_commitment_conflicts_with_renegotiation",
            "sales",
            "material",
            scope,
            f"{scope} is both a new commitment and a renegotiation",
            remediation=(
                "Return one final action for the scope: either create the "
                "commitment or renegotiate a promise from an earlier cadence."
            ),
        )
        for scope in plan.commitment_scope_conflicts()
    ]
    snapshot = _latest_snapshot_date(conn, sim_date)
    if snapshot is None:
        return checks
    availability = {
        row[0]: int(row[1] or 0) + int(row[2] or 0)
        for row in conn.execute(
            "SELECT sku, coalesce(available_units, 0), coalesce(on_order_units, 0) "
            "FROM ops.inventory_snapshots WHERE sim_date = ?",
            [snapshot],
        ).fetchall()
    }
    committed_by_sku, accounts_by_sku = _expanded_commitments(
        conn,
        sim_date,
        plan,
    )
    for sku, committed_units in sorted(committed_by_sku.items()):
        if sku not in availability:
            continue
        available = availability[sku]
        if committed_units > available:
            checks.append(
                PreflightDiagnostic(
                    "commitment_exceeds_supply",
                    "sales",
                    "material",
                    sku,
                    (
                        f"combined commitments of {committed_units:,} units "
                        f"exceed {available:,} available plus inbound"
                    ),
                    evidence={
                        "committed_units": committed_units,
                        "available_plus_inbound": available,
                        "account_ids": sorted(accounts_by_sku[sku]),
                    },
                    remediation="Renegotiate the exact commitment or coordinate a feasible supply plan.",
                )
            )
    return checks


def _warehouse_checks(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: WarehousePlan,
) -> list[PreflightDiagnostic]:
    # An unset shift count is the capacity formula, which is already sized off
    # the executable backlog; there is nothing for this check to contradict.
    if plan.shifts is None or plan.shifts <= 1:
        return []
    row = conn.execute(
        "SELECT backlog_executable_units, backlog_stock_blocked_units "
        "FROM ops.warehouse_shifts WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if row is None or int(row[0] or 0) > 0:
        return []
    return [
        PreflightDiagnostic(
            "shifts_target_stock_blocked_backlog",
            "warehouse",
            "warning",
            "shifts",
            f"{plan.shifts} shifts cannot clear the current stock-blocked backlog",
            evidence={"backlog_executable_units": int(row[0] or 0), "backlog_stock_blocked_units": int(row[1] or 0)},
            remediation="Treat the extra shift as a capacity hedge and escalate the physical supply shortfall separately.",
        )
    ]


def _sales_supply_checks(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    sales: SalesPlan,
    supply: SupplyPlan,
) -> list[PreflightDiagnostic]:
    # The individual checks already compare commitments to current supply. This
    # cross-plan check catches a same-cadence commitment that is not covered by
    # an inbound PO or a newly proposed purchase.
    prepared, _skipped = supply_purchasing.prepare_purchases(
        conn,
        sim_date,
        supply,
    )
    proposed: dict[str, int] = {}
    for item in prepared:
        sku = item.purchase.sku
        proposed[sku] = proposed.get(sku, 0) + item.qty
    committed, accounts = _expanded_commitments(conn, sim_date, sales)
    snapshot = _latest_snapshot_date(conn, sim_date)
    available = (
        {
            str(row[0]): int(row[1] or 0) + int(row[2] or 0)
            for row in conn.execute(
                "SELECT sku, available_units, on_order_units "
                "FROM ops.inventory_snapshots WHERE sim_date = ?",
                [snapshot],
            ).fetchall()
        }
        if snapshot is not None
        else {}
    )
    checks: list[PreflightDiagnostic] = []
    for sku, committed_units in sorted(committed.items()):
        current_supply = available.get(sku, 0)
        proposed_units = proposed.get(sku, 0)
        covered_units = current_supply + proposed_units
        if committed_units > covered_units:
            checks.append(
                PreflightDiagnostic(
                    "commitment_exceeds_new_purchase",
                    "supply_chain",
                    "material",
                    sku,
                    (
                        f"same-cadence commitments exceed current supply "
                        f"plus the proposed {sku} buys"
                    ),
                    evidence={
                        "committed_units": committed_units,
                        "available_plus_inbound": current_supply,
                        "proposed_purchase_units": proposed_units,
                        "covered_units": covered_units,
                        "account_ids": sorted(accounts[sku]),
                    },
                    remediation="Align the commitment and purchase proposal or record the service risk.",
                )
            )
    return checks


def _expanded_commitments(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: SalesPlan,
) -> tuple[dict[str, int], dict[str, set[str]]]:
    """Expand account-wide promises with commercial's placement weighting."""
    committed: dict[str, int] = {}
    accounts: dict[str, set[str]] = {}
    for commitment in plan.account_commitments:
        allocations: list[tuple[str, int]]
        if commitment.sku is not None:
            allocations = [(commitment.sku, commitment.committed_units)]
        else:
            placements = conn.execute(
                "SELECT sku, coalesce(weekly_sellthrough_target, 0) "
                "FROM wholesale.placements "
                "WHERE account_id = ? "
                "AND coalesce(status, 'active') = 'active' "
                "AND (start_date IS NULL OR start_date <= ?) "
                "AND (end_date IS NULL OR end_date >= ?) "
                "ORDER BY placement_id",
                [commitment.account_id, sim_date, sim_date],
            ).fetchall()
            current_total = sum(
                max(0, int(row[1] or 0)) for row in placements
            )
            remaining = commitment.committed_units
            allocations = []
            for index, (sku, current_units) in enumerate(placements):
                placements_left = len(placements) - index
                if index == len(placements) - 1:
                    units = remaining
                elif current_total > 0:
                    units = round(
                        commitment.committed_units
                        * max(0, int(current_units or 0))
                        / current_total
                    )
                    units = max(0, min(remaining, units))
                else:
                    units = remaining // placements_left
                allocations.append((str(sku), units))
                remaining -= units
        for sku, units in allocations:
            committed[sku] = committed.get(sku, 0) + units
            accounts.setdefault(sku, set()).add(commitment.account_id)
    return committed, accounts


def _latest_snapshot_date(conn: duckdb.DuckDBPyConnection, sim_date: date) -> date | None:
    row = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()
    return row[0] if row and row[0] is not None else None


def _sku_rows(conn: duckdb.DuckDBPyConnection) -> dict[str, tuple[str, float]]:
    return {
        str(row[0]): (str(row[1] or ""), float(row[2] or 0.0))
        for row in conn.execute(
            "SELECT sku, primary_supplier_id, unit_cost FROM catalog.skus "
            "WHERE coalesce(is_active, true)"
        ).fetchall()
    }




__all__ = [
    "PreflightDiagnostic",
    "PreflightOwnershipError",
    "PreflightRepairError",
    "PreflightResult",
    "preflight_plan",
    "preflight_plans",
    "preflight_with_repair",
    "record_preflight",
]
