"""Attempt extraction for the defensive operating toolkit."""

from __future__ import annotations

import json
from typing import Any, Callable

import duckdb

AddAttempt = Callable[..., None]


def add_crisis_attempts(
    conn: duckdb.DuckDBPyConnection,
    row: dict[str, Any],
    payload: dict[str, Any],
    role: str,
    add: AddAttempt,
) -> None:
    if role == "finance":
        for index, request in enumerate(
            payload.get("payables_terms_requests") or []
        ):
            bill_ids = request.get("bill_ids")
            supplier_id = request.get("supplier_id")
            add(
                row,
                "payables_terms_requests",
                "payables_terms",
                [
                    supplier_id,
                    *(bill_ids if isinstance(bill_ids, list) else []),
                    (
                        f"NEG-{row['sim_date']:%Y%m%d}-"
                        f"payables_terms-{supplier_id}-{index:02d}"
                    ),
                ],
                json.dumps(request),
                index,
            )
        capital_raise = payload.get("capital_raise_request")
        if capital_raise:
            add(
                row,
                "capital_raise_request",
                "financing",
                [
                    "company-liquidity",
                    f"NEG-{row['sim_date']:%Y%m%d}-capital_raise",
                ],
                json.dumps(capital_raise),
            )
        for index, prepayment in enumerate(
            payload.get("principal_prepayments") or []
        ):
            add(
                row,
                "principal_prepayments",
                "debt_prepayment",
                [
                    prepayment.get("facility_id"),
                    f"PREPAY-{row['sim_date']:%Y%m%d}-{index + 1:03d}",
                ],
                json.dumps(prepayment),
                index,
            )
        for field_name, kind in (
            ("approved_reduction_ids", "headcount_reduction_approval"),
            ("denied_reduction_ids", "headcount_reduction_denial"),
        ):
            for index, reduction_id in enumerate(
                payload.get(field_name) or []
            ):
                reduction = conn.execute(
                    "SELECT department_id FROM hr.headcount_reductions "
                    "WHERE reduction_id = ?",
                    [reduction_id],
                ).fetchone()
                add(
                    row,
                    field_name,
                    kind,
                    [reduction_id, reduction[0] if reduction else ""],
                    str(reduction_id),
                    index,
                )
    elif role == "sales":
        for index, item in enumerate(
            payload.get("commitment_renegotiations") or []
        ):
            account_id = item.get("account_id")
            sku = item.get("sku")
            scope = sku or "ALL"
            add(
                row,
                "commitment_renegotiations",
                "commitment_change",
                [
                    account_id,
                    sku,
                    f"{account_id}:{sku}" if sku else None,
                    (
                        f"NEG-{row['sim_date']:%Y%m%d}-"
                        f"commitment_change-{account_id}-{scope}-{index:02d}"
                    ),
                ],
                json.dumps(item),
                index,
            )
    elif role == "ceo":
        for index, item in enumerate(
            payload.get("headcount_reductions") or []
        ):
            reduction_id = (
                f"RIF-{row['sim_date']:%Y%m%d}-{index + 1:03d}"
            )
            add(
                row,
                "headcount_reductions",
                "headcount_reduction",
                [reduction_id, item.get("department_id")],
                json.dumps(item),
                index,
            )


__all__ = ["add_crisis_attempts"]
