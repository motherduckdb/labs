"""Prepare and route Supply's planned buys against canonical OTB envelopes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import duckdb

from agentic_company.agents import comms, otb
from agentic_company.agents.schemas import PlannedPO, SupplyPlan
from agentic_company.config import Settings
from agentic_company.engine.params import resolve_params
from agentic_company.engine.replenishment import (
    buy_headroom_units,
    demand_backed_quantity,
)
from agentic_company.erp import (
    audit,
    procure_to_pay,
    procure_to_pay_catalog_policy,
)
from agentic_company.erp.procure_to_pay_arrival import is_material_stockout
from agentic_company.state import append_run_log, read_state

# A planned buy is bounded by what the SKU can still absorb before it sits above
# its order-up-to target — position, so units already on the water do not get
# bought twice — or by a supplier minimum that has to clear anyway, whichever is
# larger. This replaced a flat 730-day-of-demand ceiling, which was two years of
# cover on a ~100-day pipeline and so bounded nothing a planner could propose.
# A planner may buy twice the gap for a named exception — a promotion or a season
# the trailing window cannot see yet — and no further. The same allowance
# `operating_policy.REORDER_OVERRIDE_BAND` gives a reorder-point override, for the
# same reason: the formula is the better default, not the only defensible answer.
# What it rules out is an ask with no relationship to the SKU's actual need.
MAX_BUY_COVER_BAND = 2.0


@dataclass(frozen=True)
class PreparedPurchase:
    index: int
    purchase: PlannedPO
    supplier_id: str
    qty: int
    mode: str
    unit_cost: float
    freight: float
    landed: float
    demand_backed_qty: int = 0
    demand_backed_landed: float = 0.0
    material_stockout: bool = False

    @property
    def speculative_qty(self) -> int:
        return max(0, self.qty - self.demand_backed_qty)

    @property
    def speculative_landed(self) -> float:
        return max(0.0, self.landed - self.demand_backed_landed)

    @property
    def routing_candidate(self) -> otb.RoutingCandidate:
        return otb.RoutingCandidate(
            sku=self.purchase.sku,
            landed=self.landed,
            freight=self.freight,
            mode=self.mode,
            demand_backed_landed=self.demand_backed_landed,
            material_stockout=self.material_stockout,
        )


def prepare_purchases(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: SupplyPlan,
) -> tuple[list[PreparedPurchase], list[str]]:
    """Resolve the exact quantities, freight modes, and landed costs applied."""
    suppliers = {
        row[0]: int(row[1] or 1)
        for row in conn.execute(
            "SELECT supplier_id, moq_units FROM catalog.suppliers "
            "WHERE coalesce(is_active, true)"
        ).fetchall()
    }
    if not suppliers:
        return [], []
    unit_costs = {
        row[0]: float(row[1] or 0)
        for row in conn.execute(
            "SELECT sku, unit_cost FROM catalog.skus"
        ).fetchall()
    }
    supplier_terms = {
        (str(row[0]), str(row[1])): (
            int(row[2] or suppliers.get(str(row[1]), 1)),
            float(row[3] or unit_costs.get(str(row[0]), 0.0)),
        )
        for row in conn.execute(
            "SELECT sku, supplier_id, moq_units, unit_cost "
            "FROM catalog.sku_supplier_terms "
            "WHERE status = 'active' AND effective_date <= ?",
            [sim_date],
        ).fetchall()
    }
    state = read_state(conn)
    params = resolve_params(
        conn,
        sim_date,
        company_profile=state.company_profile if state else None,
        persist=False,
        exclude_decision_ids=(f"DEC-{sim_date:%Y%m%d}-supply_chain",),
    )
    headroom = buy_headroom_units(
        conn,
        sim_date,
        params=params,
        exclude_decision_ids=(f"DEC-{sim_date:%Y%m%d}-supply_chain",),
    )
    order_multiple = max(
        1,
        int(round(float(params.supply.order_multiple_units))),
    )
    freight_rates = {
        mode: otb.freight_cost_per_unit(conn, sim_date, mode)
        for mode in ("ocean", "air")
    }
    prepared: list[PreparedPurchase] = []
    skipped: list[str] = []
    stockout_by_sku: dict[str, bool] = {}
    for index, purchase in enumerate(plan.purchase_orders):
        # The draft must name the source that the canonical catalog policy
        # permits.  Do not silently substitute the SKU primary when a draft
        # names an unknown, inactive, or unqualified supplier: besides hiding
        # a repairable plan error, that fallback can leave us indexing a
        # primary supplier absent from the active supplier map.
        supplier_id = purchase.supplier_id.strip()
        if (
            procure_to_pay_catalog_policy.catalog_reason(
                conn,
                purchase.sku,
                supplier_id,
                sim_date,
            )
            is not None
        ):
            skipped.append(purchase.sku)
            continue
        supplier_moq, unit_cost = supplier_terms.get(
            (purchase.sku, supplier_id),
            (suppliers[supplier_id], unit_costs.get(purchase.sku, 0.0)),
        )
        headroom_before = max(0.0, float(headroom.get(purchase.sku, 0.0)))
        qty = clamp_qty(
            purchase.qty,
            supplier_moq,
            headroom_before,
            order_multiple=order_multiple,
        )
        demand_backed_qty = demand_backed_quantity(
            qty,
            headroom_units=headroom_before,
            moq_units=supplier_moq,
        )
        # Two lines for the same SKU in one plan are two buys against one need,
        # so the second is sized against what the first left unfilled.
        headroom[purchase.sku] = max(
            0.0, headroom_before - float(qty)
        )
        mode = purchase.freight
        freight, landed = otb.landed_cost(
            qty,
            unit_cost,
            freight_rates.get(mode, 0.0),
        )
        material_stockout = stockout_by_sku.get(purchase.sku)
        if material_stockout is None:
            material_stockout = is_material_stockout(
                conn,
                sim_date=sim_date,
                sku=purchase.sku,
            )
            stockout_by_sku[purchase.sku] = material_stockout
        prepared.append(
            PreparedPurchase(
                index=index,
                purchase=purchase,
                supplier_id=supplier_id,
                qty=qty,
                mode=mode,
                unit_cost=unit_cost,
                freight=freight,
                landed=landed,
                demand_backed_qty=demand_backed_qty,
                demand_backed_landed=round(
                    landed * demand_backed_qty / qty, 2
                ) if qty else 0.0,
                material_stockout=material_stockout,
            )
        )
    return prepared, skipped


def apply_planned_purchases(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    plan: SupplyPlan,
    *,
    decision_id: str,
) -> None:
    """Create requests after an order-independent batch OTB allocation."""
    prepared, skipped = prepare_purchases(conn, sim_date, plan)
    budget = otb.position(conn, settings, sim_date)
    recovery = otb.recovery_position(
        conn,
        sim_date,
        standard_budget=budget.budget,
    )
    candidates = [item.routing_candidate for item in prepared]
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
        candidates=candidates,
        remaining=budget.remaining,
        recovery=recovery,
        band_remaining=budget.band_remaining,
        cash_exposure_headroom=cash_exposure_headroom,
        liquidity_exposure_headroom=liquidity_exposure_headroom,
    )
    requests: list[procure_to_pay.RequestPurchase] = []
    band_draws: dict[str, float] = {}
    cleared = 0
    for item, candidate, routing in zip(
        prepared,
        candidates,
        routings,
        strict=True,
    ):
        cleared += int(
            routing.request_type
            in {otb.DEMAND_BACKED, otb.WITHIN_OTB, otb.RECOVERY_OTB}
        )
        request_id = f"POR-{sim_date:%Y%m%d}-{item.index:03d}"
        if routing.band_draw > 0:
            band_draws[request_id] = routing.band_draw
        requests.append(
            procure_to_pay.RequestPurchase(
                command_id=f"REQUEST-{request_id}",
                sim_date=sim_date,
                request_id=request_id,
                sku=item.purchase.sku,
                qty=item.qty,
                supplier_id=item.supplier_id,
                freight_mode=item.mode,
                needed_by=item.purchase.needed_by,
                requested_by="supply_chain",
                est_unit_cost=round(item.unit_cost, 2),
                est_freight_cost=item.freight,
                est_total_cost=candidate.landed,
                request_type=routing.request_type,
                demand_backed_qty=item.demand_backed_qty,
                demand_backed_landed=item.demand_backed_landed,
                decision_id=decision_id,
            )
        )

    for request in requests:
        result = procure_to_pay.request_purchase(conn, request)
        band_draw = band_draws.get(request.request_id, 0.0)
        if result.accepted and request.request_type in {
            otb.DEMAND_BACKED,
            otb.WITHIN_OTB,
            otb.RECOVERY_OTB,
        }:
            approval = procure_to_pay.approve_purchase_request(
                conn,
                procure_to_pay.ApprovePurchaseRequest(
                    command_id=f"OTB-APPROVE-{request.request_id}",
                    sim_date=sim_date,
                    request_id=request.request_id,
                    actor_id="otb_auto",
                    correlation_id=decision_id,
                    causation_type="policy",
                    causation_id=(
                        f"open_to_buy_band:{budget.month}"
                        if band_draw > 0
                        else f"open_to_buy:{budget.month}"
                    ),
                ),
            )
            if band_draw > 0 and approval.accepted:
                _record_band_clearance(
                    conn,
                    sim_date,
                    request=request,
                    budget=budget,
                    band_draw=band_draw,
                    decision_id=decision_id,
                )
        if request.request_type not in {
            otb.DEMAND_BACKED,
            otb.WITHIN_OTB,
            otb.RECOVERY_OTB,
        }:
            comms.create_handoff(
                conn,
                handoff_id=(
                    f"HO-{sim_date:%Y%m%d}-supply-finance-"
                    f"{request.request_id}"
                ),
                sim_date=sim_date,
                from_role="supply_chain",
                to_role="finance",
                category="purchase_exception",
                subject_type="purchase_request",
                subject_id=request.request_id,
                requested_outcome="rule on the exact purchase exception",
                requested_magnitude={
                    "sku": request.sku,
                    "qty": request.qty,
                    "landed_cost": request.est_total_cost,
                    "request_type": request.request_type,
                },
                evidence_refs=(decision_id,),
                originating_decision_id=decision_id,
            )
    comms.resolve_sales_supply_handoffs(
        conn,
        sim_date,
        {
            sku: sum(request.qty for request in requests if request.sku == sku)
            for sku in {request.sku for request in requests}
        },
        resolving_decision_id=decision_id,
    )
    if requests:
        standard_draw = sum(
            candidate.speculative_landed
            if routing.request_type in {otb.DEMAND_BACKED, otb.WITHIN_OTB}
            else routing.standard_draw
            for candidate, routing in zip(candidates, routings, strict=True)
        )
        append_run_log(
            conn,
            sim_date,
            "INFO",
            "agents.supply_chain",
            (
                f"{cleared} buy(s) cleared against open-to-buy, "
                f"{len(requests) - cleared} sent to Finance"
            ),
            {
                "otb_budget": round(budget.budget, 2),
                "otb_remaining_after": round(
                    budget.remaining - standard_draw,
                    2,
                ),
                "otb_band_draw": round(sum(band_draws.values()), 2),
                "otb_advisory_overage": round(
                    sum(routing.advisory_overage for routing in routings), 2
                ),
                "demand_backed_qty": sum(
                    item.demand_backed_qty for item in prepared
                ),
                "speculative_qty": sum(
                    item.speculative_qty for item in prepared
                ),
                "demand_backed_landed": round(
                    sum(item.demand_backed_landed for item in prepared), 2
                ),
                "speculative_landed": round(
                    sum(item.speculative_landed for item in prepared), 2
                ),
            },
        )
    if skipped:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.supply_chain",
            "ineligible buy requests were dropped",
            {"skus": skipped[:20]},
        )


def _record_band_clearance(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    request: procure_to_pay.RequestPurchase,
    budget: otb.OTBPosition,
    band_draw: float,
    decision_id: str,
) -> None:
    """Put the delegated ruling on the record.

    A buy that overran the budget and cleared anyway is the one case where no
    human ruled on an exception, so the arithmetic that stood in for one has to
    be auditable: what the budget was, what the buy ran past it, and how much of
    the month's tolerance that consumed.
    """
    audit.record_event(
        conn,
        event_id=f"EVT-P2P-OTB-BAND-{request.request_id}",
        sim_date=sim_date,
        workflow="procure_to_pay",
        event_type="open_to_buy_band_clearance",
        actor_type="system",
        actor_id="otb_auto_band",
        causation_type="policy",
        causation_id=f"open_to_buy_band:{budget.month}",
        correlation_id=decision_id,
        document_type="purchase_request",
        document_id=request.request_id,
        from_status="pending",
        to_status="approved",
        outcome="accepted",
        reason_code="auto_band",
        detail={
            "request_id": request.request_id,
            "sku": request.sku,
            "estimated_total_cost": round(request.est_total_cost, 2),
            "demand_backed_qty": request.demand_backed_qty,
            "demand_backed_landed": round(request.demand_backed_landed, 2),
            "speculative_qty": max(
                0, request.qty - request.demand_backed_qty
            ),
            "speculative_landed": round(
                max(0.0, request.est_total_cost - request.demand_backed_landed),
                2,
            ),
            "budget": round(budget.budget, 2),
            "budget_source": budget.source,
            "band_draw": round(band_draw, 2),
            "band_remaining_before": round(budget.band_remaining, 2),
        },
    )


def clamp_qty(
    qty: int,
    moq: int,
    headroom_units: float,
    *,
    order_multiple: int = 1,
) -> int:
    """Hold a planned quantity inside what the SKU can still absorb.

    ``headroom_units`` is the gap between the SKU's inventory position — shelf
    stock plus units already on the water, less units already promised — and its
    order-up-to target, from :func:`engine.replenishment.buy_headroom_units`,
    widened by ``MAX_BUY_COVER_BAND``. The supplier minimum sits underneath that
    band as the floor, because an MOQ that has to clear is not something a policy
    ceiling can talk a supplier out of — but it is only ever one lot. A SKU an
    inch below target does not earn a batching allowance for lots it has no room
    for; whatever the band leaves above one MOQ is what the gap itself justifies.

    This is a ceiling on an ask, not the sizing itself. Whether the buy is worth
    making at all is still the open-to-buy desk's ruling, and a request whose need
    has since disappeared is still retired at release by
    :func:`erp.procure_to_pay_release_policy.revalidate_automatic_need`.
    """
    ceiling = max(moq, int(max(0.0, headroom_units) * MAX_BUY_COVER_BAND))
    multiple = max(1, int(order_multiple))
    ceiling = ((ceiling + multiple - 1) // multiple) * multiple
    return max(moq, min(int(qty), ceiling))


__all__ = [
    "PreparedPurchase",
    "apply_planned_purchases",
    "clamp_qty",
    "prepare_purchases",
]
