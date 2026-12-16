"""Operational routing of Sales account commitments."""

from __future__ import annotations

from datetime import date

import duckdb

from agentic_company.agents.schemas import SalesPlan
from agentic_company.agents import comms
from agentic_company.erp import account_prospects, commercial
from agentic_company.state import append_run_log

WEEKS_PER_MONTH = commercial.WEEKS_PER_MONTH


def apply_sales_commitments(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: SalesPlan,
) -> None:
    """Route typed Sales requests through the commercial ERP boundary."""
    if not plan.account_commitments:
        return
    decision_id = f"DEC-{sim_date:%Y%m%d}-sales"
    rejected: list[dict[str, str]] = []
    applied = 0
    for index, commitment in enumerate(plan.account_commitments):
        account_id = commitment.account_id.strip()
        sku = commitment.sku.strip() if commitment.sku else None
        result = commercial.apply_sales_commitment(
            conn,
            commercial.ApplySalesCommitment(
                command_id=f"SALES-COMMIT-{sim_date:%Y%m%d}-{index:04d}",
                sim_date=sim_date,
                decision_id=decision_id,
                actor_id="sales",
                account_id=account_id,
                sku=sku,
                requested_monthly_units=commitment.committed_units,
                requested_price=commitment.committed_price,
                requested_fill_rate=commitment.fill_rate_promise,
            ),
        )
        if result.outcome == "accepted":
            applied += len(result.placement_ids)
            comms.create_handoff(
                conn,
                handoff_id=(
                    f"HO-{sim_date:%Y%m%d}-sales-supply-"
                    f"{account_id}-{sku or 'all'}"
                ),
                sim_date=sim_date,
                from_role="sales",
                to_role="supply_chain",
                category="commitment_coverage",
                subject_type="account_commitment",
                subject_id=f"{account_id}:{sku or '*'}",
                requested_outcome="confirm feasible supply coverage",
                requested_magnitude={
                    "sku": sku,
                    "monthly_units": commitment.committed_units,
                    "placement_ids": list(result.placement_ids),
                },
                evidence_refs=(decision_id,),
                originating_decision_id=decision_id,
            )
        else:
            rejected.append(
                {
                    "account_id": account_id,
                    "sku": sku or "*",
                    "reason_code": result.reason_code.value,
                }
            )

    if rejected:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.sales",
            "sales commitments rejected",
            {"commitments": rejected[:20]},
        )
    append_run_log(
        conn,
        sim_date,
        "INFO",
        "agents.sales",
        "sales commitments applied",
        {
            "applied_placements": applied,
            "requested": len(plan.account_commitments),
        },
    )


def apply_account_pursuits(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: SalesPlan,
) -> None:
    """Route typed prospect pursuits through the acquisition ERP boundary."""
    decision_id = f"DEC-{sim_date:%Y%m%d}-sales"
    for pursuit in plan.account_pursuits:
        result = account_prospects.pursue_prospect(
            conn,
            account_prospects.PursueProspect(
                prospect_id=pursuit.prospect_id.strip(),
                sim_date=sim_date,
                decision_id=decision_id,
                starter_skus=tuple(pursuit.starter_skus),
                doors_asked=pursuit.doors_asked,
            ),
        )
        append_run_log(
            conn,
            sim_date,
            "INFO" if result.applied else "WARN",
            "agents.sales",
            "account pursuit application outcome",
            {
                "prospect_id": pursuit.prospect_id,
                "outcome": result.outcome,
                "reason_code": result.reason_code.value,
            },
        )
