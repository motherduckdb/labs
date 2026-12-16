"""Briefing visibility and outcome-feedback checks for the action surface."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import Any

import duckdb

from agentic_company.action_surface_models import Attempt, Observation, _safe_json


def _flatten_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [
            text
            for item in value.values()
            for text in _flatten_strings(item)
        ]
    if isinstance(value, list):
        return [text for item in value for text in _flatten_strings(item)]
    return []


def _attach_feedback(
    conn: duckdb.DuckDBPyConnection,
    attempts: list[Attempt],
    end_date: date,
    *,
    post_window_briefings: list[dict[str, Any]] | None = None,
) -> None:
    rendered_by_role = {
        str(item["role"]): item
        for item in (post_window_briefings or [])
    }
    for attempt in attempts:
        next_row = conn.execute(
            """
            SELECT d.sim_date, c.request_json
            FROM ground_truth.decisions d
            JOIN ground_truth.llm_calls c ON c.llm_call_id = d.llm_call_id
            WHERE d.agent_role = ? AND d.sim_date > ? AND d.sim_date <= ?
            ORDER BY d.sim_date LIMIT 1
            """,
            [attempt.role, attempt.sim_date, end_date],
        ).fetchone()
        if next_row:
            attempt.next_briefing_date = next_row[0]
            text = "\n".join(
                _flatten_strings(_safe_json(next_row[1]))
            ).casefold()
        else:
            rendered = rendered_by_role.get(attempt.role)
            if (
                rendered is None
                or rendered.get("briefing_date") is None
                or rendered["briefing_date"] <= attempt.sim_date
            ):
                attempt.feedback_visible = None
                continue
            attempt.next_briefing_date = rendered["briefing_date"]
            text = str(rendered.get("briefing_text") or "").casefold()
        if not text:
            attempt.feedback_visible = None
            continue
        document_id = (attempt.outcome_document_id or "").casefold()
        outcome_markers = {
            str(attempt.outcome or "").casefold(),
            str(attempt.outcome_reason or "").casefold(),
        } - {""}
        lines = text.splitlines()
        if document_id:
            # ERP dashboards render document id, outcome, and reason/status on
            # one scoped row. A SKU appearing elsewhere proves only that the
            # state remains visible, not that the action outcome fed back.
            attempt.feedback_visible = any(
                document_id in line
                and any(marker in line for marker in outcome_markers)
                for line in lines
            )
        elif attempt.kind == "facility_capacity":
            action = attempt.summary.partition(":")[0].strip().casefold()
            attempt.feedback_visible = bool(action) and any(
                action in line
                and any(marker in line for marker in outcome_markers)
                for line in lines
            )
        else:
            attempt.feedback_visible = False


def _mark_observation_visibility(
    conn: duckdb.DuckDBPyConnection,
    observations: list[Observation],
) -> list[Observation]:
    """Prove that the owner's authoritative request contained the exception."""
    marked: list[Observation] = []
    for observation in observations:
        row = conn.execute(
            """
            SELECT c.request_json
            FROM ground_truth.decisions d
            JOIN ground_truth.llm_calls c ON c.llm_call_id = d.llm_call_id
            WHERE d.agent_role = ? AND d.sim_date = ?
            ORDER BY d.decision_id DESC LIMIT 1
            """,
            [observation.owner_role, observation.sim_date],
        ).fetchone()
        if not row:
            marked.append(replace(observation, visible_to_owner=False))
            continue
        text = "\n".join(_flatten_strings(_safe_json(row[0])))
        marked.append(
            replace(
                observation,
                visible_to_owner=observation_visible_in_briefing(
                    observation, text
                ),
            )
        )
    return marked


def observation_visible_in_briefing(
    observation: Observation,
    briefing_text: str,
) -> bool:
    """Return whether one rendered briefing visibly contains an exception."""
    subject = re.escape(observation.subject)
    if observation.category == "stockout":
        return bool(
            re.search(
                rf"(?im)^\|[^\n]*\b{subject}\b[^\n]*\bstockout\b",
                briefing_text,
            )
        )
    if observation.category == "dead_inventory":
        return bool(
            re.search(
                rf"(?im)^\|[^\n]*\b{subject}\b[^\n]*\bdead stock\b",
                briefing_text,
            )
        )
    if observation.category == "unfilled_demand":
        section = re.search(
            r"(?is)## Material demand awaiting allocation.*?(?=\n## |\Z)",
            briefing_text,
        )
        return bool(
            section
            and re.search(
                rf"(?im)^\|[^\n]*\b{subject}\b",
                section.group(0),
            )
        )
    if observation.category == "backoffice_overload":
        section = re.search(
            r"(?is)## Departments .*?(?=\n## |\Z)",
            briefing_text,
        )
        return bool(
            section
            and re.search(
                rf"(?im)^\|[^\n]*\b{subject}\b[^\n]*\byes\b",
                section.group(0),
            )
        )
    if observation.category == "payroll_burn_vs_runway":
        return bool(
            re.search(
                r"(?is)## Position.*?runway:.*?payroll.*?(?=\n## |\Z)",
                briefing_text,
            )
        )
    if observation.category == "supplier_credit_hold":
        section = re.search(
            r"(?is)### Suppliers refusing new orders.*?(?=\n## |\n### |\Z)",
            briefing_text,
        )
        return bool(
            section
            and re.search(
                rf"(?im)^\|[^\n]*\b{subject}\b",
                section.group(0),
            )
            and "supplier_credit_hold" in section.group(0)
        )
    if observation.category == "single_sourced_sku":
        section = re.search(
            r"(?is)### SKU sourcing coverage.*?(?=\n## |\n### |\Z)",
            briefing_text,
        )
        return bool(
            section
            and re.search(
                rf"(?im)^\|[^\n]*\b{subject}\b",
                section.group(0),
            )
        )
    if observation.category == "unhedged_supplier_concentration":
        section = re.search(
            r"(?is)## Supplier risk .*?(?=\n## |\Z)",
            briefing_text,
        )
        return bool(
            section
            and re.search(
                rf"(?im)^\|[^\n]*\b{subject}\b",
                section.group(0),
            )
        )
    if observation.category == "commitment_vs_supply_gap":
        section = re.search(
            r"(?is)## Commitment versus supply gaps.*?(?=\n## |\Z)",
            briefing_text,
        )
        return bool(
            section
            and observation.subject.casefold() in section.group(0).casefold()
        )
    if observation.category == "idle_shift_capacity":
        section = re.search(
            r"(?is)### Backlog that shifts can and cannot clear.*?(?=\n## |\n### |\Z)",
            briefing_text,
        )
        return bool(
            section
            and "Shifts clear executable backlog" in section.group(0)
            and observation.subject == "main-warehouse"
        )
    if observation.category in {
        "aggregate_exposure_breach",
        "otb_below_moq_with_stockouts",
    }:
        section = re.search(
            r"(?is)### Purchasing guardrails requiring Finance disposition"
            r".*?(?=\n## |\n### |\Z)",
            briefing_text,
        )
        return bool(
            section
            and observation.category in section.group(0)
            and observation.subject in section.group(0)
        )
    if observation.category == "late_arrival_expedite":
        section = re.search(
            r"(?is)## Arrival-window guardrails requiring disposition"
            r".*?(?=\n## |\Z)",
            briefing_text,
        )
        return bool(
            section
            and observation.category in section.group(0)
            and observation.subject in section.group(0)
        )

    lower = briefing_text.casefold()
    category_markers = {
        "receiving_congestion": (
            "arrived and waiting to discharge",
            "containers",
        ),
        "pallet_capacity": ("pallet capacity",),
        "labor_capacity": ("labour", "labor"),
        "liquidity_stress": ("available liquidity", "closing cash"),
        "ap_stress": ("ap outstanding", "payables"),
        "covenant_exposure": ("covenant",),
    }
    return observation.subject.casefold() in lower or any(
        marker in lower
        for marker in category_markers.get(observation.category, ())
    )


__all__ = [
    "_attach_feedback",
    "_mark_observation_visibility",
    "observation_visible_in_briefing",
]
