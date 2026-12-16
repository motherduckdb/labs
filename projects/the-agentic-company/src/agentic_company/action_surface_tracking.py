"""Typed action, outcome, feedback, visibility, and deadlock reconstruction."""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Iterable

import duckdb

from agentic_company.action_surface_chains import (
    _attempt_relevant,
    _build_chains,
)
from agentic_company.action_surface_crisis_tracking import add_crisis_attempts
from agentic_company.action_surface_memo_validation import find_memo_mismatches
from agentic_company.action_surface_models import (
    Attempt,
    Observation,
    _rows,
    _safe_json,
)
from agentic_company.action_surface_visibility import (
    _attach_feedback,
    _mark_observation_visibility,
    observation_visible_in_briefing,
)


def extract_attempts(
    conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    *,
    post_window_briefings: list[dict[str, Any]] | None = None,
) -> list[Attempt]:
    attempts: list[Attempt] = []
    decisions = _rows(
        conn,
        """
        SELECT decision_id, sim_date, agent_role, decision_type, payload,
               rationale, memo_summary
        FROM ground_truth.decisions
        WHERE sim_date BETWEEN ? AND ? ORDER BY sim_date, decision_id
        """,
        [start_date, end_date],
    )
    prior_shift = conn.execute(
        """
        SELECT shifts FROM ops.warehouse_shifts
        WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1
        """,
        [start_date],
    ).fetchone()
    previous_shifts = int(prior_shift[0]) if prior_shift else None
    previous_inventory_otb: float | None = None
    prior_finance_payloads = conn.execute(
        """
        SELECT payload FROM ground_truth.decisions
        WHERE agent_role = 'finance' AND sim_date < ?
        ORDER BY sim_date DESC, decision_id DESC
        """,
        [start_date],
    ).fetchall()
    for (raw_payload,) in prior_finance_payloads:
        prior_inventory_otb = _safe_json(raw_payload).get("inventory_otb")
        if prior_inventory_otb is not None:
            previous_inventory_otb = float(prior_inventory_otb)
            break

    def add(
        row: dict[str, Any],
        field_name: str,
        kind: str,
        subjects: Iterable[Any],
        summary: str,
        ordinal: int = 0,
    ) -> None:
        clean = [
            str(subject).strip()
            for subject in subjects
            if subject is not None and str(subject).strip()
        ]
        attempts.append(
            Attempt(
                attempt_id=f"{row['decision_id']}:{field_name}:{ordinal}",
                sim_date=row["sim_date"],
                role=str(row["agent_role"]),
                field=field_name,
                kind=kind,
                subjects=clean,
                decision_id=str(row["decision_id"]),
                summary=summary,
                outcome_ref=str(row["decision_id"]),
            )
        )

    for row in decisions:
        payload = _safe_json(row["payload"])
        role = str(row["agent_role"])
        if role == "supply_chain":
            for i, item in enumerate(payload.get("purchase_orders") or []):
                add(row, "purchase_orders", "purchase", [item.get("sku")], json.dumps(item), i)
            for i, item in enumerate(
                payload.get("second_source_requests") or []
            ):
                sku = item.get("sku")
                supplier_id = item.get("supplier_id")
                add(
                    row,
                    "second_source_requests",
                    "second_source",
                    [
                        sku,
                        supplier_id,
                        (
                            f"NEG-{row['sim_date']:%Y%m%d}-"
                            f"supplier_qualification-{sku}-{supplier_id}-{i:02d}"
                        ),
                    ],
                    json.dumps(item),
                    i,
                )
            for i, item in enumerate(payload.get("reorder_point_updates") or []):
                add(row, "reorder_point_updates", "inventory_policy", [item.get("sku")], json.dumps(item), i)
            for i, item in enumerate(payload.get("liquidation_proposals") or []):
                add(row, "liquidation_proposals", "liquidation", [item.get("sku")], json.dumps(item), i)
            for i, value in enumerate(payload.get("cancel_purchase_order_ids") or []):
                sku_row = conn.execute(
                    "SELECT sku FROM ops.purchase_orders WHERE po_id = ?", [value]
                ).fetchone()
                add(row, "cancel_purchase_order_ids", "po_cancellation", [value, sku_row[0] if sku_row else ""], str(value), i)
            for i, value in enumerate(payload.get("expedite_skus") or []):
                add(row, "expedite_skus", "expedite", [value], str(value), i)
            for i, value in enumerate(
                payload.get("expedite_purchase_order_ids") or []
            ):
                sku_row = conn.execute(
                    "SELECT sku FROM ops.purchase_orders WHERE po_id = ?", [value]
                ).fetchone()
                add(
                    row,
                    "expedite_purchase_order_ids",
                    "expedite",
                    [value, sku_row[0] if sku_row else ""],
                    str(value),
                    i,
                )
        elif role == "warehouse":
            shifts = int(payload.get("shifts") or 1)
            if previous_shifts is None or shifts != previous_shifts:
                add(row, "shifts", "labor_capacity", ["main-warehouse"], f"{shifts} shift(s)")
            previous_shifts = shifts
            priority_policy = payload.get("receiving_priority_policy")
            if priority_policy:
                priority_skus = priority_policy.get("sku_sequence") or []
                add(
                    row,
                    "receiving_priority_policy",
                    "receiving_priority",
                    ["main-dock", *priority_skus],
                    json.dumps(priority_policy),
                )
            legacy_priority = payload.get("receiving_priority") or []
            if legacy_priority:
                add(
                    row,
                    "receiving_priority",
                    "receiving_priority",
                    ["main-dock", *legacy_priority],
                    json.dumps(legacy_priority),
                )
            action = payload.get("facility_action")
            if action and action != "none":
                add(row, "facility_action", "facility_capacity", ["main-dock", "main-warehouse"], f"{action}: {payload.get('facility_action_pallets', 0)} pallets")
            if payload.get("escalations"):
                add(row, "escalations", "explicit_escalation", ["main-dock", "main-warehouse"], json.dumps(payload["escalations"]))
        elif role == "finance":
            inventory_otb = payload.get("inventory_otb")
            if inventory_otb is not None:
                resolved_otb = float(inventory_otb)
                if (
                    previous_inventory_otb is None
                    or resolved_otb != previous_inventory_otb
                ):
                    add(
                        row,
                        "inventory_otb",
                        "liquidity_policy",
                        ["company-liquidity", "overdue-ap"],
                        str(inventory_otb),
                    )
                previous_inventory_otb = resolved_otb
            recovery_otb = payload.get("recovery_otb")
            if recovery_otb:
                add(
                    row,
                    "recovery_otb",
                    "recovery_otb",
                    list(recovery_otb.get("sku_allowlist") or []),
                    json.dumps(recovery_otb),
                )
            for i, override in enumerate(
                payload.get("exposure_overrides") or []
            ):
                add(
                    row,
                    "exposure_overrides",
                    "exposure_override",
                    list(override.get("po_ids") or []),
                    json.dumps(override),
                    i,
                )
            for field_name, kind in (
                ("approved_po_ids", "purchase_approval"),
                ("denied_po_ids", "purchase_denial"),
            ):
                for i, value in enumerate(payload.get(field_name) or []):
                    request = conn.execute(
                        "SELECT supplier_id, sku FROM ops.po_requests "
                        "WHERE po_request_id = ?",
                        [value],
                    ).fetchone()
                    add(
                        row,
                        field_name,
                        kind,
                        [
                            value,
                            request[0] if request else "",
                            request[1] if request else "",
                        ],
                        str(value),
                        i,
                    )
            for field_name, kind in (
                ("approved_req_ids", "headcount_approval"),
                ("denied_req_ids", "headcount_denial"),
            ):
                for i, value in enumerate(payload.get(field_name) or []):
                    req_row = conn.execute(
                        "SELECT department_id FROM hr.requisitions "
                        "WHERE req_id = ?",
                        [value],
                    ).fetchone()
                    add(
                        row,
                        field_name,
                        kind,
                        [value, req_row[0] if req_row else ""],
                        str(value),
                        i,
                    )
            if payload.get("loan_request"):
                add(row, "loan_request", "financing", ["company-liquidity", "overdue-ap"], json.dumps(payload["loan_request"]))
            add_crisis_attempts(conn, row, payload, role, add)
            disposition_kinds = {
                "escalated": "explicit_escalation",
                "accepted_failure": "explicit_acceptance",
            }
            for i, item in enumerate(
                payload.get("covenant_dispositions") or []
            ):
                disposition = str(item.get("disposition") or "")
                add(
                    row,
                    "covenant_dispositions",
                    disposition_kinds.get(
                        disposition, "explicit_acceptance"
                    ),
                    [item.get("facility_id")],
                    json.dumps(item),
                    i,
                )
            for i, item in enumerate(
                payload.get("exception_dispositions") or []
            ):
                disposition = str(item.get("disposition") or "")
                add(
                    row,
                    "exception_dispositions",
                    disposition_kinds.get(
                        disposition, "explicit_acceptance"
                    ),
                    [item.get("subject")],
                    json.dumps(item),
                    i,
                )
        elif role == "sales":
            for i, item in enumerate(payload.get("account_commitments") or []):
                add(row, "account_commitments", "account_remediation", [item.get("account_id"), item.get("sku")], json.dumps(item), i)
            add_crisis_attempts(conn, row, payload, role, add)
            for i, item in enumerate(payload.get("account_pursuits") or []):
                add(
                    row,
                    "account_pursuits",
                    "account_acquisition",
                    [item.get("prospect_id")],
                    json.dumps(item),
                    i,
                )
        elif role == "product":
            for i, value in enumerate(payload.get("discontinuations") or []):
                add(row, "discontinuations", "discontinuation", [value], str(value), i)
            platforms = (
                payload.get("platform_proposals")
                if "platform_proposals" in payload
                else payload.get("new_products")
            ) or []
            for i, item in enumerate(platforms):
                add(
                    row,
                    (
                        "platform_proposals"
                        if "platform_proposals" in payload
                        else "new_products"
                    ),
                    "launch_proposal",
                    [item.get("name")],
                    json.dumps(item),
                    i,
                )
            variants = payload.get("product_variant_proposals") or payload.get("colorway_proposals") or []
            for i, item in enumerate(variants):
                add(row, "product_variant_proposals", "launch_proposal", [item.get("variant_name") or item.get("colorway")], json.dumps(item), i)
        elif role == "ceo":
            for field_name, kind in (
                ("launch_approvals", "launch_approval"),
                ("launch_rejections", "launch_rejection"),
                ("capex_approvals", "capex_approval"),
            ):
                for i, value in enumerate(payload.get(field_name) or []):
                    add(row, field_name, kind, [value], str(value), i)
            for i, authorization in enumerate(
                payload.get("capex_authorizations") or []
            ):
                add(
                    row,
                    "capex_authorizations",
                    "capex_authorization",
                    [
                        authorization.get("quote_id"),
                        authorization.get("proposal_id"),
                    ],
                    json.dumps(authorization),
                    i,
                )
            action = payload.get("facility_action")
            if action and action != "none":
                add(row, "facility_action", "facility_capacity", ["main-dock", "main-warehouse"], f"{action}: {payload.get('facility_action_pallets', 0)} pallets")
            if payload.get("headcount_requests"):
                for i, item in enumerate(payload["headcount_requests"]):
                    add(
                        row,
                        "headcount_requests",
                        "headcount",
                        [item.get("department_id")],
                        json.dumps(item),
                        i,
                    )
            add_crisis_attempts(conn, row, payload, role, add)
            disposition_kinds = {
                "adapted": "explicit_adaptation",
                "escalated": "explicit_escalation",
                "accepted_failure": "explicit_acceptance",
            }
            for i, item in enumerate(
                payload.get("exception_dispositions") or []
            ):
                disposition = str(item.get("disposition") or "")
                add(
                    row,
                    "exception_dispositions",
                    disposition_kinds.get(
                        disposition, "explicit_acceptance"
                    ),
                    [item.get("subject")],
                    json.dumps(item),
                    i,
                )
            if payload.get("budget_envelopes"):
                add(row, "budget_envelopes", "liquidity_policy", ["company-liquidity", "overdue-ap"], json.dumps(payload["budget_envelopes"]))
        elif role == "marketing":
            if payload.get("promos"):
                for i, item in enumerate(payload["promos"]):
                    add(row, "promos", "promotion", item.get("sku_scope") or [], json.dumps(item), i)
            if payload.get("spend_by_channel"):
                add(row, "spend_by_channel", "marketing_policy", ["company-liquidity"], json.dumps(payload["spend_by_channel"]))

        if role == "supply_chain":
            disposition_kinds = {
                "adapted": "explicit_adaptation",
                "escalated": "explicit_escalation",
                "accepted_failure": "explicit_acceptance",
            }
            for i, item in enumerate(payload.get("exception_dispositions") or []):
                disposition = str(item.get("disposition") or "")
                subject = item.get("subject")
                subjects = [subject]
                if item.get("category") in {
                    "purchase_block",
                    "discontinued_inbound",
                }:
                    sku_row = conn.execute(
                        "SELECT sku FROM ops.purchase_orders WHERE po_id = ?",
                        [subject],
                    ).fetchone()
                    if sku_row:
                        subjects.append(sku_row[0])
                add(
                    row,
                    "exception_dispositions",
                    disposition_kinds.get(disposition, "explicit_acceptance"),
                    subjects,
                    json.dumps(item),
                    i,
                )

    _attach_outcomes(conn, attempts)
    _attach_feedback(
        conn,
        attempts,
        end_date,
        post_window_briefings=post_window_briefings,
    )
    return attempts


def _attach_outcomes(
    conn: duckdb.DuckDBPyConnection, attempts: list[Attempt]
) -> None:
    for attempt in attempts:
        attempt.outcome = ""
        attempt.outcome_reason = None
        attempt.outcome_ref = None
        attempt.outcome_event_type = None
        attempt.outcome_document_id = None

        events = _rows(
            conn,
            """
            SELECT event_id, event_type, document_id, actor_id, causation_id,
                   correlation_id, outcome, reason_code, detail
            FROM workflow.events
            WHERE correlation_id = ? OR causation_id = ?
               OR (
                    sim_date = ?
                    AND event_type IN (
                        'payables_terms_negotiation',
                        'loan_negotiation_ruling',
                        'commitment_renegotiation',
                        'supplier_qualification'
                    )
               )
            ORDER BY sim_date, created_at, event_id
            """,
            [attempt.decision_id, attempt.decision_id, attempt.sim_date],
        )

        def matches_subject(event: dict[str, Any]) -> bool:
            subjects = {
                subject.casefold() for subject in attempt.subjects if subject
            }
            if not subjects:
                return False
            detail = _safe_json(event.get("detail"))
            values = {
                str(event.get("document_id") or "").casefold(),
                *(
                    str(detail.get(key) or "").casefold()
                    for key in (
                        "sku",
                        "po_id",
                        "request_id",
                        "account_id",
                        "supplier_id",
                    )
                ),
            }
            values.update(
                str(value).casefold()
                for key in ("override_po_ids", "recovery_sku_allowlist")
                for value in (detail.get(key) or [])
            )
            return bool(subjects & values) or any(
                value.endswith(f":{subject}")
                for value in values
                for subject in subjects
            )

        relevant: list[dict[str, Any]] = []
        if attempt.kind == "liquidation":
            relevant = [
                event
                for event in events
                if event["event_type"] == "inventory_liquidation"
                and matches_subject(event)
            ]
        elif attempt.kind == "po_cancellation":
            relevant = [
                event
                for event in events
                if event["event_type"] == "purchase_order_cancelled"
                and matches_subject(event)
            ]
        elif (
            attempt.kind == "expedite"
            and attempt.field == "expedite_purchase_order_ids"
        ):
            relevant = [
                event
                for event in events
                if event["event_type"] == "purchase_order_expedited"
                and matches_subject(event)
            ]
        elif attempt.kind == "expedite" and attempt.field == "expedite_skus":
            relevant = [
                event
                for event in events
                if event["event_type"] == "request_purchase"
                and matches_subject(event)
                and conn.execute(
                    """
                    SELECT coalesce(freight_mode, '') = 'air'
                    FROM ops.po_requests WHERE po_request_id = ?
                    """,
                    [event["document_id"]],
                ).fetchone()
                == (True,)
            ]
        elif attempt.kind == "inventory_policy":
            relevant = [
                event
                for event in events
                if event["event_type"] == "inventory_policy_updated"
                and matches_subject(event)
            ]
        elif attempt.kind in {"purchase", "purchase_approval", "purchase_denial"}:
            relevant = [
                event
                for event in events
                if event["event_type"] in {
                    "request_purchase",
                    "approve_purchase_request",
                    "deny_purchase_request",
                    "release_purchase_order",
                }
                and matches_subject(event)
            ]
        elif attempt.kind == "second_source":
            subjects = {
                subject.casefold()
                for subject in attempt.subjects
                if subject
            }
            expected_negotiations = {
                subject
                for subject in subjects
                if subject.startswith("neg-")
            }
            relevant = []
            for event in events:
                if event["event_type"] not in {
                    "supplier_qualification",
                    "supplier_qualification_completed",
                }:
                    continue
                if (
                    str(event.get("causation_id") or "").casefold()
                    in expected_negotiations
                ):
                    relevant.append(event)
                    continue
                qualification = conn.execute(
                    """
                    SELECT sku, supplier_id
                    FROM ops.supplier_qualifications
                    WHERE qualification_id = ?
                    """,
                    [event["document_id"]],
                ).fetchone()
                if qualification and {
                    str(qualification[0]).casefold(),
                    str(qualification[1]).casefold(),
                } <= subjects:
                    relevant.append(event)
        elif attempt.kind in {"headcount_approval", "headcount_denial"}:
            expected_request_id = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "headcount_requisition_ruling"
                and str(event.get("document_id") or "").casefold()
                == expected_request_id
            ]
        elif attempt.kind in {
            "headcount_reduction_approval",
            "headcount_reduction_denial",
        }:
            expected_reduction_id = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "headcount_reduction_ruling"
                and str(event.get("document_id") or "").casefold()
                == expected_reduction_id
            ]
        elif attempt.kind == "headcount":
            expected_department = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "headcount_requisition_requested"
                and str(
                    _safe_json(event.get("detail")).get("department_id")
                    or ""
                ).casefold()
                == expected_department
            ]
        elif attempt.kind == "headcount_reduction":
            expected_reduction_id = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "headcount_reduction_requested"
                and str(event.get("document_id") or "").casefold()
                == expected_reduction_id
            ]
        elif (
            attempt.kind == "liquidity_policy"
            and attempt.role == "finance"
            and attempt.field == "inventory_otb"
        ):
            relevant = [
                event
                for event in events
                if event["event_type"] == "inventory_otb_policy"
                and str(event.get("document_id") or "")
                == f"INVENTORY-OTB-{attempt.sim_date:%Y%m%d}"
            ]
        elif attempt.kind == "financing":
            expected_negotiations = {
                subject.casefold()
                for subject in attempt.subjects
                if subject.casefold().startswith("neg-")
            }
            relevant = [
                event
                for event in events
                if event["event_type"] == "loan_negotiation_ruling"
                and (
                    (
                        expected_negotiations
                        and str(event.get("causation_id") or "").casefold()
                        in expected_negotiations
                    )
                    or (
                        not expected_negotiations
                        and attempt.decision_id
                        in {
                            str(event.get("causation_id") or ""),
                            str(event.get("correlation_id") or ""),
                        }
                    )
                )
            ]
        elif attempt.kind == "payables_terms":
            expected_negotiation = next(
                (
                    subject.casefold()
                    for subject in attempt.subjects
                    if subject.casefold().startswith("neg-")
                ),
                "",
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "payables_terms_negotiation"
                and str(event.get("causation_id") or "").casefold()
                == expected_negotiation
            ]
        elif attempt.kind == "recovery_otb":
            relevant = [
                event
                for event in events
                if event["event_type"] == "recovery_otb_policy"
                and matches_subject(event)
            ]
        elif attempt.kind == "exposure_override":
            relevant = [
                event
                for event in events
                if event["event_type"] == "purchase_exposure_override"
                and matches_subject(event)
            ]
        elif attempt.kind == "commitment_change":
            expected_negotiation = next(
                (
                    subject.casefold()
                    for subject in attempt.subjects
                    if subject.casefold().startswith("neg-")
                ),
                "",
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "commitment_renegotiation"
                and str(event.get("causation_id") or "").casefold()
                == expected_negotiation
            ]
        elif attempt.kind == "account_remediation":
            expected_account = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            expected_sku = (
                attempt.subjects[1].casefold()
                if len(attempt.subjects) > 1
                else ""
            )
            relevant = []
            for event in events:
                if event["event_type"] != "sales_account_commitment":
                    continue
                detail = _safe_json(event.get("detail"))
                if (
                    str(detail.get("account_id") or "").casefold()
                    != expected_account
                    or str(detail.get("sku") or "").casefold() != expected_sku
                ):
                    continue
                relevant.append(event)
        elif attempt.kind == "account_acquisition":
            expected_prospect = (
                attempt.subjects[0].casefold()
                if attempt.subjects
                else ""
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "account_pursuit"
                and str(event.get("document_id") or "").casefold()
                == expected_prospect
            ]
        elif attempt.kind == "receiving_priority":
            relevant = []
            for event in events:
                detail = _safe_json(event.get("detail"))
                has_candidate = bool(detail.get("ordered_container_ids"))
                if (
                    event["event_type"] == "receiving_priority_ruling"
                    and str(event.get("document_id") or "")
                    == f"RECEIVING-PRIORITY-{attempt.decision_id}"
                    # A daily no-candidate pass can emit an accepted ruling,
                    # but it did not exercise the policy against inventory and
                    # cannot reset a material congestion deadlock. Rejections
                    # remain real attempts with persisted reason codes.
                    and (event["outcome"] == "rejected" or has_candidate)
                ):
                    relevant.append(event)
        elif attempt.kind == "discontinuation":
            expected_sku = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "sku_discontinuation"
                and str(
                    _safe_json(event.get("detail")).get("sku") or ""
                ).casefold()
                == expected_sku
            ]
        elif attempt.kind in {"launch_approval", "launch_rejection"}:
            expected_name = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            ruling = (
                "approval"
                if attempt.kind == "launch_approval"
                else "rejection"
            )
            document_prefix = (
                f"launch-ruling-{attempt.sim_date:%Y%m%d}-"
                f"{ruling}-"
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "launch_ruling"
                and str(event.get("document_id") or "")
                .casefold()
                .startswith(document_prefix)
                and str(
                    _safe_json(event.get("detail")).get("requested_name") or ""
                ).casefold()
                == expected_name
            ]
            if (
                attempt.kind == "launch_approval"
                and relevant
                and relevant[-1]["outcome"] == "accepted"
                and relevant[-1]["reason_code"]
                == "routed_to_capex_workflow"
            ):
                quote_events = _rows(
                    conn,
                    """
                    SELECT e.event_id, e.event_type, e.document_id,
                           e.outcome, e.reason_code, e.detail
                    FROM ops.supplier_quote_commitments q
                    JOIN workflow.events e
                      ON e.document_id = q.quote_id
                     AND e.event_type = 'supplier_quote_commitment'
                    WHERE q.quote_date = ?
                      AND lower(json_extract_string(
                          q.proposal_payload, '$.name')) = ?
                    ORDER BY e.sim_date, e.created_at, e.event_id
                    """,
                    [attempt.sim_date, expected_name],
                )
                if quote_events:
                    relevant = [quote_events[-1]]
        elif attempt.kind == "capex_authorization":
            expected_quote_id = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "supplier_quote_authority"
                and str(
                    _safe_json(event.get("detail")).get("quote_id") or ""
                ).casefold()
                == expected_quote_id
            ]
        elif attempt.kind == "labor_capacity":
            expected_shifts = int(
                _safe_json(
                    conn.execute(
                        "SELECT payload FROM ground_truth.decisions "
                        "WHERE decision_id = ?",
                        [attempt.decision_id],
                    ).fetchone()[0]
                ).get("shifts")
                or 1
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "warehouse_shift_plan"
                and event["outcome"] in {"accepted", "rejected"}
                and int(
                    _safe_json(event.get("detail")).get(
                        "requested_shifts"
                    )
                    or 0
                )
                == expected_shifts
            ]
        elif attempt.kind == "promotion":
            expected_sku = (
                attempt.subjects[0].casefold() if attempt.subjects else ""
            )
            relevant = [
                event
                for event in events
                if event["event_type"] == "marketing_campaign_ruling"
                and (
                    not expected_sku
                    or expected_sku
                    in {
                        str(value).casefold()
                        for value in (
                            _safe_json(event.get("detail")).get("sku_scope")
                            or ()
                        )
                    }
                )
            ]
        elif attempt.kind in {
            "explicit_adaptation",
            "explicit_escalation",
            "explicit_acceptance",
        }:
            relevant = [
                event
                for event in events
                if event["event_type"] == "business_exception_disposition"
                and matches_subject(event)
            ]
        if relevant:
            event = relevant[-1]
            attempt.outcome = str(event["outcome"])
            attempt.outcome_reason = str(event["reason_code"] or "")
            attempt.outcome_ref = str(event["event_id"])
            attempt.outcome_event_type = str(event["event_type"])
            attempt.outcome_document_id = str(event["document_id"] or "")
            continue
        if attempt.kind == "facility_capacity":
            row = conn.execute(
                "SELECT payload FROM ground_truth.decisions WHERE decision_id = ?",
                [attempt.decision_id],
            ).fetchone()
            result = (_safe_json(row[0]).get("facility_action_result") if row else None) or {}
            if result:
                attempt.outcome = str(result.get("status") or "persisted")
                attempt.outcome_reason = str(result.get("reason") or "")
                attempt.outcome_ref = (
                    f"ground_truth.decisions:{attempt.decision_id}:"
                    "facility_action_result"
                )
        elif attempt.kind == "inventory_policy":
            subject = attempt.subjects[0] if attempt.subjects else ""
            row = conn.execute(
                """
                SELECT param_path FROM ground_truth.params_daily
                WHERE sim_date = ? AND source = 'lever'
                  AND param_path IN (?, ?)
                ORDER BY param_path LIMIT 1
                """,
                [
                    attempt.sim_date,
                    f"supply.reorder_point_units_by_sku.{subject}",
                    f"supply.safety_stock_units_by_sku.{subject}",
                ],
            ).fetchone()
            if row:
                attempt.outcome = "applied"
                attempt.outcome_reason = "parameter_in_force"
                attempt.outcome_ref = f"ground_truth.params_daily:{row[0]}"
        elif attempt.kind == "promotion":
            subject = attempt.subjects[0] if attempt.subjects else ""
            row = conn.execute(
                """
                SELECT campaign_id FROM marketing.campaigns
                WHERE campaign_id LIKE ?
                  AND (? = '' OR contains(lower(coalesce(sku_scope, '')), lower(?)))
                ORDER BY campaign_id LIMIT 1
                """,
                [f"CMP-{attempt.sim_date:%Y%m%d}-%", subject, subject],
            ).fetchone()
            if row:
                attempt.outcome = "applied"
                attempt.outcome_reason = "campaign_created"
                attempt.outcome_ref = f"marketing.campaigns:{row[0]}"
        elif attempt.kind == "marketing_policy":
            row = conn.execute(
                """
                SELECT param_path FROM ground_truth.params_daily
                WHERE sim_date = ? AND source = 'lever'
                  AND param_path LIKE 'channels.%.daily_spend'
                ORDER BY param_path LIMIT 1
                """,
                [attempt.sim_date],
            ).fetchone()
            if row:
                attempt.outcome = "applied"
                attempt.outcome_reason = "parameter_in_force"
                attempt.outcome_ref = f"ground_truth.params_daily:{row[0]}"
        elif attempt.kind == "headcount":
            department_id = attempt.subjects[0] if attempt.subjects else ""
            row = conn.execute(
                """
                SELECT req_id FROM hr.requisitions
                WHERE sim_date = ? AND requested_by = 'ceo'
                  AND lower(coalesce(department_id, '')) = lower(?)
                ORDER BY req_id LIMIT 1
                """,
                [attempt.sim_date, department_id],
            ).fetchone()
            if row:
                attempt.outcome = "applied"
                attempt.outcome_reason = "requisition_opened"
                attempt.outcome_ref = f"hr.requisitions:{row[0]}"
        if not attempt.outcome and attempt.outcome_reason is None:
            attempt.outcome_reason = "no_persisted_application_outcome"
