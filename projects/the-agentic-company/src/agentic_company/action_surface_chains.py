"""Correlate material exceptions with typed attempts and lifecycle closure."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, timedelta

from agentic_company.action_surface_models import (
    MONTHLY_ROLES,
    WEEKLY_ROLES,
    Attempt,
    ExceptionChain,
    Observation,
)
from agentic_company.engine.simtime import is_first_monday, is_monday


def _attempt_relevant(
    observation: Observation,
    attempt: Attempt,
    *,
    allow_prior: bool = False,
) -> bool:
    if not allow_prior and attempt.sim_date < observation.sim_date:
        return False
    subjects = {subject.casefold() for subject in attempt.subjects}
    subject_match = observation.subject.casefold() in subjects
    dispositions = {
        "explicit_adaptation",
        "explicit_escalation",
        "explicit_acceptance",
    }
    category_kinds = {
        "stockout": {
            "purchase",
            "inventory_policy",
            "expedite",
            "receiving_priority",
            "facility_capacity",
            *dispositions,
        },
        "unfilled_demand": {
            "purchase",
            "inventory_policy",
            "expedite",
            "receiving_priority",
            "facility_capacity",
            *dispositions,
        },
        "receiving_congestion": {
            "facility_capacity",
            "receiving_priority",
            "liquidation",
            "po_cancellation",
            "explicit_escalation",
        },
        "pallet_capacity": {
            "facility_capacity",
            "liquidation",
            "po_cancellation",
            "explicit_escalation",
        },
        "labor_capacity": {
            "labor_capacity",
            "headcount",
            "headcount_approval",
            "headcount_denial",
            "explicit_escalation",
        },
        "idle_shift_capacity": {
            "labor_capacity",
            "headcount",
            "headcount_approval",
            "headcount_denial",
            "explicit_escalation",
        },
        "backoffice_overload": {"headcount", *dispositions},
        "payroll_burn_vs_runway": {
            "headcount_reduction",
            "headcount_reduction_approval",
            "headcount_reduction_denial",
            "financing",
            "liquidity_policy",
            *dispositions,
        },
        "dead_inventory": {
            "liquidation",
            "po_cancellation",
            "inventory_policy",
            "discontinuation",
            "promotion",
            *dispositions,
        },
        "discontinued_inbound": {"po_cancellation", *dispositions},
        "purchase_block": {
            "purchase_approval",
            "purchase_denial",
            "purchase",
            "financing",
            "liquidity_policy",
            *dispositions,
        },
        "aggregate_exposure_breach": {
            "exposure_override",
            "purchase_denial",
            "financing",
            "liquidity_policy",
            *dispositions,
        },
        "late_arrival_expedite": {
            "exposure_override",
            "purchase_denial",
            "purchase",
            "expedite",
            *dispositions,
        },
        "otb_below_moq_with_stockouts": {
            "recovery_otb",
            "liquidity_policy",
            "purchase_approval",
            "purchase_denial",
            *dispositions,
        },
        "liquidity_stress": {
            "financing",
            "liquidity_policy",
            "purchase_denial",
        },
        "ap_stress": {
            "financing",
            "liquidity_policy",
            "payables_terms",
            "purchase_denial",
        },
        "supplier_credit_hold": {
            "financing",
            "liquidity_policy",
            "payables_terms",
            "purchase_approval",
            "purchase_denial",
            *dispositions,
        },
        "single_sourced_sku": {
            "second_source",
            *dispositions,
        },
        "unhedged_supplier_concentration": {
            "second_source",
            *dispositions,
        },
        "commitment_vs_supply_gap": {
            "commitment_change",
            *dispositions,
        },
        "covenant_exposure": {
            "financing",
            "liquidity_policy",
            "purchase_denial",
            "explicit_escalation",
            "explicit_acceptance",
        },
        "wholesale_deterioration": {
            "account_remediation",
            "purchase",
            "expedite",
            "receiving_priority",
            "facility_capacity",
        },
        "material_chargebacks": {
            "account_remediation",
            "receiving_priority",
            "facility_capacity",
        },
        "launch_governance": {
            "launch_approval",
            "launch_rejection",
            "capex_approval",
            "capex_authorization",
            "discontinuation",
        },
        "launch_underperformance": {"discontinuation"},
    }
    if attempt.kind not in category_kinds.get(observation.category, set()):
        return False
    if observation.category == "labor_capacity" and attempt.kind in {
        "headcount",
        "headcount_approval",
        "headcount_denial",
    }:
        return "dept-warehouse" in subjects
    if observation.category == "backoffice_overload":
        return (
            attempt.role == "ceo"
            and attempt.kind
            in {
                "headcount",
                "explicit_adaptation",
                "explicit_escalation",
                "explicit_acceptance",
            }
            and subject_match
        )
    if observation.category == "supplier_credit_hold":
        if attempt.role != "finance":
            return False
        if attempt.kind in {"financing", "liquidity_policy"}:
            return True
        return subject_match
    if observation.category == "single_sourced_sku":
        return attempt.role == "supply_chain" and subject_match and (
            attempt.kind == "second_source"
            or attempt.kind in dispositions
        )
    if observation.category == "unhedged_supplier_concentration":
        return attempt.role == "supply_chain" and (
            attempt.kind == "second_source" or subject_match
        )
    if observation.category == "commitment_vs_supply_gap":
        return attempt.role == "sales" and subject_match
    if observation.category == "payroll_burn_vs_runway":
        return attempt.role in {"ceo", "finance"} and attempt.kind in {
            "headcount_reduction",
            "headcount_reduction_approval",
            "headcount_reduction_denial",
            "financing",
            "liquidity_policy",
            *dispositions,
        }
    if observation.category == "covenant_exposure" and attempt.kind in {
        "explicit_escalation",
        "explicit_acceptance",
    }:
        return subject_match
    collective = observation.category in {
        "receiving_congestion",
        "pallet_capacity",
        "labor_capacity",
        "liquidity_stress",
        "ap_stress",
        "covenant_exposure",
    }
    return subject_match or collective or (
        observation.category == "purchase_block"
        and attempt.kind in {"financing", "liquidity_policy"}
    )


def _owner_cadences(
    start_date: date, end_date: date, owner_role: str
) -> list[date]:
    days: list[date] = []
    current = start_date
    while current <= end_date:
        if owner_role in WEEKLY_ROLES and is_monday(current):
            days.append(current)
        elif owner_role in MONTHLY_ROLES and is_first_monday(current):
            days.append(current)
        current += timedelta(days=1)
    return days


def _is_final_lifecycle_terminal(
    attempt: Attempt,
    category: str,
) -> bool:
    """Recognize exact lifecycle closure only after outcome feedback."""
    if (
        category
        not in {
            "dead_inventory",
            "launch_governance",
            "launch_underperformance",
        }
        or attempt.feedback_visible is not True
        or not attempt.outcome_ref
        or not attempt.outcome_document_id
    ):
        return False
    exact_terminal = {
        (
            "launch_approval",
            "launch_ruling",
            "accepted",
            "materialized",
        ),
        (
            "launch_rejection",
            "launch_ruling",
            "accepted",
            "launch_rejected",
        ),
        (
            "discontinuation",
            "sku_discontinuation",
            "accepted",
            "applied",
        ),
        (
            "discontinuation",
            "sku_discontinuation",
            "rejected",
            "already_discontinued",
        ),
        (
            "capex_authorization",
            "supplier_quote_authority",
            "accepted",
            "applied",
        ),
        (
            "capex_authorization",
            "supplier_quote_authority",
            "accepted",
            "already_materialized",
        ),
        (
            "capex_authorization",
            "supplier_quote_authority",
            "rejected",
            "below_unit_margin_floor",
        ),
        (
            "capex_authorization",
            "supplier_quote_authority",
            "rejected",
            "implausible_target_price",
        ),
    }
    return (
        attempt.kind,
        attempt.outcome_event_type,
        attempt.outcome,
        attempt.outcome_reason,
    ) in exact_terminal


def _prior_accepted_failure_feedback(
    observation: Observation,
    attempt: Attempt,
) -> bool:
    """Recognize an exact prior acceptance proved in this cadence's briefing."""
    return (
        attempt.kind == "explicit_acceptance"
        and attempt.sim_date < observation.sim_date
        and attempt.next_briefing_date == observation.sim_date
        and attempt.feedback_visible is True
        and attempt.outcome == "accepted"
        and attempt.outcome_reason == "accepted_failure"
        and str(attempt.outcome_document_id or "").casefold()
        == observation.exception_id.casefold()
        and observation.subject.casefold()
        in {subject.casefold() for subject in attempt.subjects}
    )


def _is_exact_terminal_acceptance(
    observation: Observation,
    attempt: Attempt,
) -> bool:
    """Require an exact accepted-failure outcome and its required feedback."""
    exact_outcome = (
        attempt.kind == "explicit_acceptance"
        and attempt.outcome == "accepted"
        and attempt.outcome_reason == "accepted_failure"
        and attempt.outcome_event_type == "business_exception_disposition"
        and str(attempt.outcome_document_id or "").casefold()
        == observation.exception_id.casefold()
        and observation.subject.casefold()
        in {subject.casefold() for subject in attempt.subjects}
    )
    return exact_outcome and attempt.feedback_visible is True


def _build_chains(
    observations: list[Observation],
    attempts: list[Attempt],
    start_date: date,
    end_date: date,
) -> list[ExceptionChain]:
    grouped: dict[str, list[Observation]] = {}
    for observation in observations:
        grouped.setdefault(observation.exception_id, []).append(observation)
    chains: list[ExceptionChain] = []
    for exception_id, occurrences in sorted(grouped.items()):
        occurrences.sort(key=lambda item: item.sim_date)
        first = occurrences[0]
        current_and_later = [
            attempt
            for attempt in attempts
            if _attempt_relevant(first, attempt)
            and attempt.sim_date <= occurrences[-1].sim_date
        ]
        prior_acceptances = [
            attempt
            for attempt in attempts
            if _prior_accepted_failure_feedback(first, attempt)
        ]
        prior_decision_ids = {
            attempt.decision_id for attempt in prior_acceptances
        }
        supporting_prior_attempts = [
            attempt
            for attempt in attempts
            if attempt.decision_id in prior_decision_ids
            and _attempt_relevant(first, attempt, allow_prior=True)
        ]
        relevant = sorted(
            {
                attempt.attempt_id: attempt
                for attempt in [
                    *supporting_prior_attempts,
                    *current_and_later,
                ]
            }.values(),
            key=lambda attempt: (attempt.sim_date, attempt.attempt_id),
        )
        occurrence_dates = {item.sim_date for item in occurrences}
        cadences = _owner_cadences(start_date, end_date, first.owner_role)
        explicit_terminal_attempts = [
            attempt
            for attempt in relevant
            if attempt.outcome_ref
            and _is_exact_terminal_acceptance(
                first,
                attempt,
            )
        ]
        boundary_terminal_attempts = [
            attempt
            for attempt in relevant
            if _is_final_lifecycle_terminal(
                attempt,
                first.category,
            )
        ]
        terminal_attempts = [
            *explicit_terminal_attempts,
            *boundary_terminal_attempts,
        ]
        first_terminal_date = min(
            (attempt.sim_date for attempt in terminal_attempts),
            default=None,
        )
        consecutive_without_progress = 0
        deadlocked = False
        for current in cadences:
            if first_terminal_date is not None and current > first_terminal_date:
                break
            if current not in occurrence_dates:
                consecutive_without_progress = 0
                continue
            progress = any(
                attempt.sim_date == current
                and bool(attempt.outcome)
                and bool(attempt.outcome_ref)
                for attempt in relevant
            )
            consecutive_without_progress = (
                0 if progress else consecutive_without_progress + 1
            )
            if consecutive_without_progress >= 2:
                deadlocked = True
        complete_attempts = [
            attempt
            for attempt in relevant
            if attempt.outcome
            and attempt.outcome_ref
            and (
                attempt.feedback_visible is True
                or attempt in explicit_terminal_attempts
                or attempt in boundary_terminal_attempts
            )
        ]
        absent_at_later_cadence = bool(
            cadences and occurrences[-1].sim_date < cadences[-1]
        )
        resolved = bool(terminal_attempts) or (
            absent_at_later_cadence and bool(complete_attempts)
        )
        terminal_attempt = (
            terminal_attempts[-1]
            if terminal_attempts
            else complete_attempts[-1]
            if resolved and complete_attempts
            else None
        )
        chains.append(
            ExceptionChain(
                exception_id=exception_id,
                category=first.category,
                owner_role=first.owner_role,
                cadence=first.cadence,
                subject=first.subject,
                first_observed=first.sim_date,
                last_observed=occurrences[-1].sim_date,
                observations=[asdict(item) for item in occurrences],
                attempts=[asdict(item) for item in relevant],
                resolved=resolved,
                deadlocked=deadlocked,
                invisible=any(
                    item.visible_to_owner is not True for item in occurrences
                ),
                unexplained=not complete_attempts,
                consecutive_cadences_without_progress=(
                    consecutive_without_progress
                ),
                terminal_outcome=(
                    f"{terminal_attempt.outcome}:"
                    f"{terminal_attempt.outcome_reason or terminal_attempt.kind}"
                    if terminal_attempt
                    else None
                ),
            )
        )
    return chains
