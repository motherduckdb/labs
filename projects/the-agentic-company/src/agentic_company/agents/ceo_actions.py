"""Apply CEO staffing, exception, and product-governance decisions."""

from __future__ import annotations

from datetime import date
from typing import Any

import duckdb

from agentic_company.agents.department_plans import latest_payload
from agentic_company.agents.schemas import CEODecision, ProductPlan
from agentic_company.engine.params import resolve_params
from agentic_company.erp import audit, catalog, crisis_actions, headcount, product_development
from agentic_company.state import append_run_log, read_state


def record_backoffice_dispositions(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    decision: CEODecision,
) -> None:
    """Persist a typed terminal path for overload that cannot justify a req."""
    decision_id = f"DEC-{sim_date:%Y%m%d}-ceo"
    for ordinal, disposition in enumerate(
        decision.exception_dispositions,
        start=1,
    ):
        department_id = disposition.subject.strip()
        latest_load = conn.execute(
            """
            SELECT coalesce(binding, false)
            FROM hr.department_load_daily
            WHERE department_id = ? AND sim_date < ?
            ORDER BY sim_date DESC
            LIMIT 1
            """,
            [department_id, sim_date],
        ).fetchone()
        accepted = bool(latest_load and latest_load[0])
        audit.record_event(
            conn,
            event_id=(
                f"EVT-CEO-BACKOFFICE-DISPOSITION-"
                f"{sim_date:%Y%m%d}-{ordinal:04d}"
            ),
            sim_date=sim_date,
            workflow="hire_to_retire",
            event_type="business_exception_disposition",
            actor_type="agent",
            actor_id="ceo",
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="business_exception",
            document_id=f"backoffice_overload:{department_id}",
            from_status="binding" if accepted else "not_binding",
            to_status=(
                disposition.disposition if accepted else "rejected"
            ),
            outcome="accepted" if accepted else "rejected",
            reason_code=(
                disposition.disposition
                if accepted
                else "no_active_backoffice_overload"
            ),
            detail={"department_id": department_id},
        )


def open_requisitions(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    decision: CEODecision,
) -> None:
    """Turn the CEO's consolidated asks into pending requisitions.

    HR's proposal is the sizing, where there is one. A request naming a live
    proposal opens under that proposal's role title and for no more heads than it
    proposes; a request for a department HR has not proposed for is still allowed
    — a company may staff a capability before the load shows up — but never for
    more heads in one month than HR's own physics would ever ask for.

    Pay is the department's band either way, which is the figure payroll will
    actually charge. Letting the request price itself meant Finance ruled on a
    number that had nothing to do with the cost: a `$1` requisition read as free,
    was approved as free, and the filled head then drew the department average
    every month it existed.
    """
    if not decision.headcount_requests:
        return
    # Imported here rather than at module scope: `hiring_signals` reads the
    # engine's published loads, and this module is imported by the ERP gates.
    from agentic_company.agents import hiring_signals

    state = read_state(conn)
    params = resolve_params(
        conn,
        sim_date,
        company_profile=state.company_profile if state else None,
        persist=False,
    )
    known = {
        row[0]: float(row[1] or 0)
        for row in conn.execute(
            "SELECT department_id, coalesce(avg_salary, 0) "
            "FROM hr.departments"
        ).fetchall()
    }
    proposed = [
        proposal
        for proposal in hiring_signals.proposals(conn, sim_date)
        if proposal.is_hire
    ]
    by_id = {proposal.proposal_id: proposal for proposal in proposed}
    by_department = {proposal.department_id: proposal for proposal in proposed}

    unknown: list[str] = []
    trimmed: list[str] = []
    # Seats already spent against each department's ceiling. The contract refuses
    # a decision that names a department twice, and this is the same cap read a
    # second time underneath it: a ceiling applied per list entry hands a
    # one-head proposal its full sizing once per entry, so an ask split in two is
    # HR's arithmetic doubled.
    spent: dict[str, int] = {}
    for index, request in enumerate(decision.headcount_requests):
        department_id = request.department_id.strip()
        proposal = by_id.get(request.proposal_id.strip()) or by_department.get(
            department_id
        )
        if proposal is not None and proposal.department_id != department_id:
            # A proposal id belonging to another department is not this
            # department's evidence, so the request stands on its own.
            proposal = by_department.get(department_id)
        ceiling = (
            proposal.proposed_count
            if proposal is not None
            else hiring_signals.MAX_PROPOSED_HEADS
        )
        allowance = ceiling - spent.get(department_id, 0)
        seats = max(0, min(request.headcount, allowance))
        spent[department_id] = spent.get(department_id, 0) + seats
        if seats < request.headcount:
            trimmed.append(
                f"{department_id}:{request.headcount}->{seats}"
            )
        role_title = (
            proposal.role_title if proposal is not None else request.role_title
        )
        salary = _department_salary(params, known, department_id)
        for seat in range(seats):
            request_id = (
                f"REQ-{sim_date:%Y%m%d}-CEO-{index:02d}-{seat:02d}"
            )
            result = headcount.request_requisition(
                conn,
                headcount.RequestHeadcountRequisition(
                    command_id=f"CEO-REQUEST-{request_id}",
                    sim_date=sim_date,
                    request_id=request_id,
                    department_id=department_id,
                    role_title=role_title,
                    salary=round(salary, 2),
                    justification=request.justification,
                    actor_id="ceo",
                    decision_id=f"DEC-{sim_date:%Y%m%d}-ceo",
                ),
            )
            if result.reason_code is headcount.ReasonCode.UNKNOWN_DEPARTMENT:
                unknown.append(department_id)
    if unknown:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.ceo",
            "headcount requests for unknown departments were dropped",
            {"departments": unknown[:20]},
        )
    if trimmed:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.ceo",
            "headcount requests were trimmed to the heads HR proposed",
            {"requests": trimmed[:20]},
        )


def _department_salary(
    params: Any,
    stored: dict[str, float],
    department_id: str,
) -> float:
    """What payroll will charge for a head in this department.

    The same order :func:`engine.hr._salary_for` resolves at payroll time, so a
    requisition costs what the head costs and Finance rules on the real number.
    """
    banded = stored.get(department_id, 0.0)
    if banded > 0:
        return banded
    return float(
        params.hr.salary_by_department.get(
            department_id, params.hr.default_salary
        )
    )


def open_headcount_reductions(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    decision: CEODecision,
) -> None:
    decision_id = f"DEC-{sim_date:%Y%m%d}-ceo"
    for ordinal, reduction in enumerate(
        decision.headcount_reductions,
        start=1,
    ):
        reduction_id = f"RIF-{sim_date:%Y%m%d}-{ordinal:03d}"
        crisis_actions.request_headcount_reduction(
            conn,
            crisis_actions.RequestHeadcountReduction(
                reduction_id=reduction_id,
                sim_date=sim_date,
                department_id=reduction.department_id.strip(),
                headcount=reduction.headcount,
                rationale=reduction.rationale,
                decision_id=decision_id,
            ),
        )


def approved(
    approvals: set[str],
    variant_name: str,
    product_id: str,
) -> bool:
    variant_name = variant_name.strip().lower()
    product_id = product_id.strip().lower()
    if not variant_name:
        return False
    return any(
        variant_name in approval
        or approval in variant_name
        or approval == f"{product_id} {variant_name}"
        for approval in approvals
    )


def create_product_variant(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    product_id: str,
    variant_name: str,
    proposal: dict[str, Any],
) -> str | None:
    """Compatibility shim for callers migrating to the catalog command API."""
    command_suffix = "".join(
        character if character.isalnum() else "-"
        for character in f"{product_id}-{variant_name}"
    ).strip("-")
    result = catalog.create_product_variant(
        conn,
        catalog.CreateProductVariant(
            command_id=(
                f"CATALOG-VARIANT-{sim_date:%Y%m%d}-{command_suffix}"
            ),
            sim_date=sim_date,
            product_id=product_id,
            variant_name=variant_name,
            target_price=proposal.get("target_price"),
            actor_id="ceo",
            decision_id=f"DEC-{sim_date:%Y%m%d}-ceo",
        ),
    )
    return result.sku if result.applied else None





# ---------------------------------------------------------------- CEO


def apply_ceo_decision(conn: duckdb.DuckDBPyConnection, sim_date: date, decision: CEODecision) -> None:
    """The refund-leniency lever and the envelopes ride in the decision payload,
    which `resolve_params` reads. What needs doing here is the launch rulings —
    an approved product variant becomes a real SKU — and opening the headcount reqs
    Finance will rule on."""
    record_backoffice_dispositions(conn, sim_date, decision)
    open_requisitions(conn, sim_date, decision)
    open_headcount_reductions(conn, sim_date, decision)

    plan = latest_payload(conn, "product_plan", sim_date)
    # `colorway_proposals` is accepted for replaying old decisions, but new
    # ProductPlan payloads serialize the generic product-variant name.
    variant_proposals = (
        plan.get("product_variant_proposals")
        or plan.get("colorway_proposals")
        or []
    )
    canonical_platforms = list(plan.get("platform_proposals") or [])
    legacy_products = (
        list(plan.get("new_products") or [])
        if "platform_proposals" not in plan
        else []
    )
    proposals = [
        {
            "kind": "product_variant",
            "name": str(
                proposal.get("variant_name") or proposal.get("colorway", "")
            ).strip(),
            "product_id": str(proposal.get("product_id", "")).strip(),
            "payload": proposal,
        }
        for proposal in variant_proposals
    ] + [
        {
            "kind": "platform",
            "name": str(proposal.get("name", "")).strip(),
            "product_id": "",
            "payload": proposal,
        }
        for proposal in canonical_platforms
    ] + [
        {
            "kind": "product",
            "name": str(proposal.get("name", "")).strip(),
            "product_id": "",
            "payload": proposal,
        }
        for proposal in legacy_products
    ]
    proposals = [proposal for proposal in proposals if proposal["name"]]
    conflicts = {
        name.strip().casefold()
        for name in decision.launch_approvals
        if name.strip()
    } & {
        name.strip().casefold()
        for name in decision.launch_rejections
        if name.strip()
    }
    decision_id = f"DEC-{sim_date:%Y%m%d}-ceo"
    created: list[str] = []

    def matching_proposals(requested_name: str) -> list[dict[str, Any]]:
        normalized = requested_name.strip().casefold()
        if not normalized:
            return []
        return [
            proposal
            for proposal in proposals
            if approved(
                {normalized},
                str(proposal["name"]),
                str(proposal["product_id"]),
            )
        ]

    def record_ruling(
        *,
        ruling: str,
        ordinal: int,
        requested_name: str,
        proposal: dict[str, Any] | None,
        accepted: bool,
        reason_code: str,
        sku: str | None = None,
        to_status_override: str | None = None,
    ) -> None:
        document_id = (
            f"LAUNCH-RULING-{sim_date:%Y%m%d}-{ruling.upper()}-{ordinal:04d}"
        )
        audit.record_event(
            conn,
            event_id=f"EVT-{document_id}",
            sim_date=sim_date,
            workflow="product_lifecycle",
            event_type="launch_ruling",
            actor_type="agent",
            actor_id="ceo",
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="launch_proposal_ruling",
            document_id=document_id,
            from_status="proposed" if proposal else "requested",
            to_status=to_status_override or (
                "materialized"
                if accepted and ruling == "approval"
                else "rejected"
            ),
            outcome="accepted" if accepted else "rejected",
            reason_code=reason_code,
            detail={
                "requested_name": requested_name,
                "proposal_name": proposal["name"] if proposal else None,
                "product_id": proposal["product_id"] if proposal else None,
                "sku": sku,
            },
        )

    for ordinal, requested_name in enumerate(decision.launch_approvals, start=1):
        requested_name = requested_name.strip()
        matches = matching_proposals(requested_name)
        proposal = matches[0] if len(matches) == 1 else None
        if not requested_name:
            record_ruling(
                ruling="approval",
                ordinal=ordinal,
                requested_name=requested_name,
                proposal=None,
                accepted=False,
                reason_code="empty_proposal_name",
            )
            continue
        if requested_name.casefold() in conflicts:
            record_ruling(
                ruling="approval",
                ordinal=ordinal,
                requested_name=requested_name,
                proposal=proposal,
                accepted=False,
                reason_code="conflicting_ruling",
            )
            continue
        if not matches:
            record_ruling(
                ruling="approval",
                ordinal=ordinal,
                requested_name=requested_name,
                proposal=None,
                accepted=False,
                reason_code="unknown_launch_proposal",
            )
            continue
        if len(matches) > 1:
            record_ruling(
                ruling="approval",
                ordinal=ordinal,
                requested_name=requested_name,
                proposal=None,
                accepted=False,
                reason_code="ambiguous_launch_proposal",
            )
            continue

        payload = proposal["payload"]
        sku: str | None = None
        queued = False
        rejection_reason: str | None = None
        if proposal["kind"] == "product_variant":
            queue_result = product_development.queue_variant(
                conn,
                command_id=(
                    f"CATALOG-VARIANT-{sim_date:%Y%m%d}-{ordinal:04d}"
                ),
                sim_date=sim_date,
                product_id=str(proposal["product_id"]),
                variant_name=str(proposal["name"]),
                target_price=payload.get("target_price"),
                decision_id=decision_id,
            )
            queued = queue_result.status == "queued"
            if not queued:
                rejection_reason = queue_result.reason_code
        elif proposal["kind"] == "platform" or payload.get("platform_new"):
            record_ruling(
                ruling="approval",
                ordinal=ordinal,
                requested_name=requested_name,
                proposal=proposal,
                accepted=True,
                reason_code="routed_to_capex_workflow",
                to_status_override="pending_supplier_quote",
            )
            continue
        else:
            category = str(payload.get("category", "")).strip().lower()
            sibling = conn.execute(
                "SELECT product_id FROM catalog.products WHERE lower(category) = ? "
                "AND coalesce(status, 'active') = 'active' "
                "ORDER BY product_id LIMIT 1",
                [category],
            ).fetchone()
            if sibling:
                queue_result = product_development.queue_variant(
                    conn,
                    command_id=(
                        f"CATALOG-VARIANT-{sim_date:%Y%m%d}-{ordinal:04d}"
                    ),
                    sim_date=sim_date,
                    product_id=str(sibling[0]),
                    variant_name=str(proposal["name"]),
                    target_price=payload.get("target_price"),
                    decision_id=decision_id,
                )
                queued = queue_result.status == "queued"
                rejection_reason = (
                    None
                    if queued
                    else queue_result.reason_code
                )
            else:
                rejection_reason = "no_materializable_active_platform"

        if queued:
            created.append(str(proposal["name"]))
            record_ruling(
                ruling="approval",
                ordinal=ordinal,
                requested_name=requested_name,
                proposal=proposal,
                accepted=True,
                reason_code="queued_for_development",
                to_status_override="development_queued",
            )
        elif sku:
            created.append(sku)
            record_ruling(
                ruling="approval",
                ordinal=ordinal,
                requested_name=requested_name,
                proposal=proposal,
                accepted=True,
                reason_code="materialized",
                sku=sku,
            )
        else:
            record_ruling(
                ruling="approval",
                ordinal=ordinal,
                requested_name=requested_name,
                proposal=proposal,
                accepted=False,
                reason_code=rejection_reason or "materialization_failed",
            )

    for ordinal, requested_name in enumerate(decision.launch_rejections, start=1):
        requested_name = requested_name.strip()
        matches = matching_proposals(requested_name)
        proposal = matches[0] if len(matches) == 1 else None
        if not requested_name:
            reason = "empty_proposal_name"
        elif requested_name.casefold() in conflicts:
            reason = "conflicting_ruling"
        elif not matches:
            reason = "unknown_launch_proposal"
        elif len(matches) > 1:
            reason = "ambiguous_launch_proposal"
        else:
            reason = "launch_rejected"
        record_ruling(
            ruling="rejection",
            ordinal=ordinal,
            requested_name=requested_name,
            proposal=proposal,
            accepted=reason == "launch_rejected",
            reason_code=reason,
        )

    if created:
        append_run_log(
            conn, sim_date, "INFO", "agents.ceo",
            f"CEO queued {len(created)} product development program(s)",
            {"skus": created},
        )
    approval_names = {
        name.strip().casefold()
        for name in decision.launch_approvals
        if name.strip()
    }
    rejected = [
        str(proposal["name"])
        for proposal in proposals
        if not approved(
            approval_names,
            str(proposal["name"]),
            str(proposal["product_id"]),
        )
    ]
    unapproved_platforms = [*canonical_platforms, *legacy_products]
    if unapproved_platforms or rejected:
        # New *platforms* need tooling capex posted inside the day's ledger, which
        # the agent phase cannot do (it runs before the day's context exists).
        # They stay recorded proposals until the capex path lands.
        append_run_log(
            conn, sim_date, "INFO", "agents.ceo",
            "platform proposals and rejected product variants were recorded but not materialised",
            {"platforms": len(unapproved_platforms), "rejected_product_variants": rejected},
        )
    if decision.launch_rejections:
        append_run_log(
            conn,
            sim_date,
            "INFO",
            "agents.ceo",
            "CEO rejected launch proposals",
            {
                "proposals": sorted(
                    name.strip()
                    for name in decision.launch_rejections
                    if name.strip()
                )
            },
        )

__all__ = [
    "approved",
    "apply_ceo_decision",
    "create_product_variant",
    "open_headcount_reductions",
    "open_requisitions",
    "record_backoffice_dispositions",
]
