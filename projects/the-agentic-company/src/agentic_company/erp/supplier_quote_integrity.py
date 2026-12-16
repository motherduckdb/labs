"""Replay restoration and integrity for supplier quote commitments."""

from __future__ import annotations

import json
from datetime import date
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.erp.procure_to_pay import StructuralViolation


def assert_consistent(conn: duckdb.DuckDBPyConnection) -> None:
    """Reject any incoherent quote, authority, materialization, or posting."""
    _assert_quotes_consistent(conn, where_sql="", params=[])


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Check quote lifecycle documents or economics changed by this day."""
    _assert_quotes_consistent(
        conn,
        where_sql=(
            "WHERE q.quote_date = ? OR q.authority_date = ? "
            "OR q.resolved_date = ? OR EXISTS ("
            "SELECT 1 FROM finance.capex c "
            "WHERE c.capex_id = q.capex_id AND c.sim_date = ?)"
        ),
        params=[sim_date, sim_date, sim_date, sim_date],
    )


def _assert_quotes_consistent(
    conn: duckdb.DuckDBPyConnection,
    *,
    where_sql: str,
    params: list[Any],
) -> None:
    cursor = conn.execute(
        "SELECT q.* FROM ops.supplier_quote_commitments q "
        f"{where_sql} ORDER BY q.quote_id",
        params,
    )
    columns = [description[0] for description in (cursor.description or ())]
    quotes = [
        dict(zip(columns, row, strict=True))
        for row in cursor.fetchall()
    ]
    cash_dates: set[date] = set()
    for quote in quotes:
        _assert_quote_economics(quote)
        _assert_quote_creation_event(conn, quote)
        _assert_authority_event(conn, quote)
        if quote["status"] == "accepted":
            _assert_materialized_graph(conn, quote)
            _assert_development_completion_event(conn, quote)
            _assert_capex_posting(conn, quote)
            cash_dates.add(quote["resolved_date"])
        else:
            _assert_not_materialized(conn, quote)
    for cash_date in cash_dates:
        _assert_capex_cash_bucket(conn, cash_date)


def _assert_quote_economics(quote: dict[str, Any]) -> None:
    status = str(quote["status"] or "")
    if status not in {"pending", "rejected", "developing", "accepted"}:
        _fail(quote, f"illegal status {status!r}")
    if not str(quote["quote_id"] or "").strip():
        _fail(quote, "missing quote_id")
    if not str(quote["proposal_id"] or "").strip():
        _fail(quote, "missing proposal_id")
    if int(quote["moq_units"] or 0) <= 0:
        _fail(quote, "non-positive MOQ")
    if int(quote["lead_time_days"] or 0) <= 0:
        _fail(quote, "non-positive lead time")
    deposit = float(quote["deposit_pct"])
    if not 0.0 <= deposit <= 1.0:
        _fail(quote, "deposit percentage outside 0..1")
    if int(quote["payment_terms_days"] or 0) < 0:
        _fail(quote, "negative payment terms")
    if float(quote["tooling_cost"] or 0.0) <= 0:
        _fail(quote, "non-positive tooling cost")
    if float(quote["unit_cost"] or 0.0) < 0:
        _fail(quote, "negative unit cost")
    if float(quote["target_price"] or 0.0) <= 0:
        _fail(quote, "non-positive target price")

    materialized = (
        quote["product_id"],
        quote["materialized_sku"],
        quote["capex_id"],
    )
    if status == "accepted":
        if quote["reason_code"] != "applied":
            _fail(quote, "accepted quote reason is not applied")
        if any(value is None for value in materialized):
            _fail(quote, "accepted quote lacks materialization ids")
        if quote["resolved_date"] is None:
            _fail(quote, "accepted quote lacks resolved_date")
        if (
            quote["authority_date"] is None
            or quote["authority_date"] > quote["resolved_date"]
        ):
            _fail(quote, "accepted quote resolves before its authority")
        if not str(quote["authority_decision_id"] or "").strip():
            _fail(quote, "accepted quote lacks authority decision")
        if quote["authorized_max_amount"] is None:
            _fail(quote, "accepted quote lacks bounded authority amount")
        if float(quote["authorized_max_amount"]) + 0.005 < float(
            quote["tooling_cost"]
        ):
            _fail(quote, "accepted tooling exceeds bounded authority")
    elif status == "developing":
        if quote["reason_code"] != "queued_for_development":
            _fail(quote, "developing quote reason is not queued")
        if any(value is not None for value in materialized):
            _fail(quote, "developing quote carries materialization ids")
        if quote["resolved_date"] is not None:
            _fail(quote, "developing quote has a terminal resolved_date")
        if not str(quote["authority_decision_id"] or "").strip():
            _fail(quote, "developing quote lacks authority decision")
        if quote["authority_date"] is None:
            _fail(quote, "developing quote lacks authority date")
        if quote["authorized_max_amount"] is None:
            _fail(quote, "developing quote lacks bounded authority amount")
        if float(quote["authorized_max_amount"]) + 0.005 < float(
            quote["tooling_cost"]
        ):
            _fail(quote, "developing tooling exceeds bounded authority")
    elif (
        status == "rejected"
        and quote["reason_code"] == "supplier_credit_hold"
    ):
        if quote["resolved_date"] != quote["quote_date"]:
            _fail(quote, "credit-hold rejection must resolve on quote date")
        if (
            quote["authority_date"] is not None
            or quote["authority_decision_id"] is not None
            or quote["authorized_max_amount"] is not None
        ):
            _fail(quote, "credit-hold rejection carries capex authority")
    elif any(value is not None for value in materialized):
        _fail(quote, f"{status} quote carries materialization ids")
    elif status == "pending" and quote["resolved_date"] is not None:
        _fail(quote, "pending quote has a terminal resolved_date")


def _assert_quote_creation_event(
    conn: duckdb.DuckDBPyConnection, quote: dict[str, Any]
) -> None:
    credit_hold_rejection = (
        quote["status"] == "rejected"
        and quote["reason_code"] == "supplier_credit_hold"
    )
    rows = conn.execute(
        "SELECT outcome, reason_code, correlation_id, detail "
        "FROM workflow.events "
        "WHERE workflow = 'product_lifecycle' "
        "AND event_type = 'supplier_quote_commitment' "
        "AND document_type = 'supplier_quote' AND document_id = ?",
        [quote["quote_id"]],
    ).fetchall()
    if len(rows) != 1:
        _fail(quote, f"expected one quote-commitment event, found {len(rows)}")
    outcome, reason, correlation, raw_detail = rows[0]
    detail = _event_detail(quote, raw_detail)
    if (
        outcome != ("rejected" if credit_hold_rejection else "pending")
        or reason
        != (
            "supplier_credit_hold"
            if credit_hold_rejection
            else "awaiting_capex_authority"
        )
        or correlation != quote["proposal_id"]
        or detail.get("quote_id") != quote["quote_id"]
        or detail.get("proposal_id") != quote["proposal_id"]
        or not _same_money(detail.get("tooling_cost"), quote["tooling_cost"])
    ):
        _fail(quote, "quote-commitment event disagrees with quote document")


def _assert_authority_event(
    conn: duckdb.DuckDBPyConnection, quote: dict[str, Any]
) -> None:
    status = str(quote["status"])
    reason = str(quote["reason_code"])
    if status == "rejected" and reason == "supplier_credit_hold":
        return
    if status == "pending" and reason == "awaiting_capex_authority":
        if quote["authority_date"] is not None:
            _fail(quote, "unattempted pending quote has authority_date")
        return
    if quote["authority_date"] is None:
        _fail(quote, f"{status} quote lacks authority_date")
    rows = conn.execute(
        "SELECT outcome, reason_code, causation_id, detail "
        "FROM workflow.events "
        "WHERE workflow = 'product_lifecycle' "
        "AND event_type = 'supplier_quote_authority' "
        "AND correlation_id = ? AND sim_date = ? "
        "AND causation_id = ? ORDER BY event_id",
        [
            quote["quote_id"],
            quote["authority_date"],
            quote["authority_decision_id"],
        ],
    ).fetchall()
    completion_count = conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE workflow = 'product_lifecycle' "
        "AND event_type = 'product_development_completed' "
        "AND document_type = 'supplier_quote' AND document_id = ?",
        [quote["quote_id"]],
    ).fetchone()[0]
    queued_lifecycle = status == "developing" or completion_count > 0
    expected_outcome = (
        "accepted" if status in {"developing", "accepted"} else "rejected"
    )
    expected_reason = (
        "queued_for_development"
        if queued_lifecycle
        else ("applied" if status == "accepted" else reason)
    )
    matching = [
        row
        for row in rows
        if row[0] == expected_outcome and row[1] == expected_reason
    ]
    if len(matching) != 1:
        _fail(
            quote,
            "authority outcome does not link exactly once to current quote state",
        )
    detail = _event_detail(quote, matching[0][3])
    if (
        detail.get("quote_id") != quote["quote_id"]
        or detail.get("proposal_id") != quote["proposal_id"]
        or not _same_money(
            detail.get("max_amount"), quote["authorized_max_amount"]
        )
    ):
        _fail(quote, "authority event detail disagrees with quote document")


def _assert_development_completion_event(
    conn: duckdb.DuckDBPyConnection, quote: dict[str, Any]
) -> None:
    """Require exact feedback for queued lifecycle completions.

    Older accepted quote graphs predate the Product queue and carry an
    ``applied`` authority event. They remain valid. New graphs carry a queued
    authority event plus one completion event.
    """
    authority = conn.execute(
        "SELECT reason_code FROM workflow.events "
        "WHERE workflow = 'product_lifecycle' "
        "AND event_type = 'supplier_quote_authority' "
        "AND correlation_id = ? AND sim_date = ? "
        "AND causation_id = ? AND outcome = 'accepted' "
        "ORDER BY event_id",
        [
            quote["quote_id"],
            quote["authority_date"],
            quote["authority_decision_id"],
        ],
    ).fetchall()
    if authority == [("applied",)]:
        return
    rows = conn.execute(
        "SELECT sim_date, outcome, reason_code, causation_id, detail "
        "FROM workflow.events "
        "WHERE workflow = 'product_lifecycle' "
        "AND event_type = 'product_development_completed' "
        "AND document_type = 'supplier_quote' AND document_id = ?",
        [quote["quote_id"]],
    ).fetchall()
    if len(rows) != 1:
        _fail(
            quote,
            f"expected one development-completion event, found {len(rows)}",
        )
    sim_date, outcome, reason, causation, raw_detail = rows[0]
    detail = _event_detail(quote, raw_detail)
    if (
        sim_date != quote["resolved_date"]
        or outcome != "accepted"
        or reason != "applied"
        or causation != f"DEV-{quote['quote_id']}"
        or detail.get("quote_id") != quote["quote_id"]
        or detail.get("proposal_id") != quote["proposal_id"]
        or detail.get("product_id") != quote["product_id"]
        or detail.get("sku") != quote["materialized_sku"]
        or detail.get("capex_id") != quote["capex_id"]
    ):
        _fail(quote, "development-completion event disagrees with quote")


def _assert_materialized_graph(
    conn: duckdb.DuckDBPyConnection, quote: dict[str, Any]
) -> None:
    digest = _quote_digest(quote)
    expected_ids = (
        f"PRD-{digest}",
        f"SKU-{digest}",
        f"CPX-PLT-{digest}",
    )
    actual_ids = (
        quote["product_id"],
        quote["materialized_sku"],
        quote["capex_id"],
    )
    if actual_ids != expected_ids:
        _fail(quote, "materialized ids are not deterministic quote-owned ids")

    product = conn.execute(
        "SELECT platform_id, tooling_id, target_price, created_sim_date "
        "FROM catalog.products WHERE product_id = ?",
        [quote["product_id"]],
    ).fetchone()
    sku = conn.execute(
        "SELECT product_id, unit_cost, list_price, primary_supplier_id, "
        "       created_sim_date "
        "FROM catalog.skus WHERE sku = ?",
        [quote["materialized_sku"]],
    ).fetchone()
    if product is None or sku is None:
        _fail(quote, "accepted quote lacks product or SKU")
    platform_id, tooling_id, product_price, product_created = product
    (
        sku_product,
        sku_cost,
        sku_price,
        sku_supplier,
        sku_created,
    ) = sku
    if (
        sku_product != quote["product_id"]
        or sku_supplier != quote["supplier_id"]
        or product_created != quote["resolved_date"]
        or sku_created != quote["resolved_date"]
        or not _same_money(product_price, quote["target_price"])
        or not _same_money(sku_price, quote["target_price"])
        or not _same_money(sku_cost, quote["unit_cost"])
    ):
        _fail(quote, "product or SKU economics disagree with accepted quote")

    tooling = conn.execute(
        "SELECT product_platform, supplier_id, cost, capitalized_date "
        "FROM catalog.tooling_assets WHERE tooling_id = ?",
        [tooling_id],
    ).fetchone()
    capex = conn.execute(
        "SELECT sim_date, asset_type, ref_id, amount, capitalized_date "
        "FROM finance.capex WHERE capex_id = ?",
        [quote["capex_id"]],
    ).fetchone()
    terms = conn.execute(
        "SELECT sku, supplier_id, moq_units, lead_time_days, deposit_pct, "
        "       payment_terms_days, effective_date, status "
        "FROM catalog.sku_supplier_terms WHERE quote_id = ?",
        [quote["quote_id"]],
    ).fetchall()
    if tooling is None or capex is None or len(terms) != 1:
        _fail(quote, "accepted quote lacks tooling, capex, or exact SKU terms")
    if (
        tooling[0] != platform_id
        or tooling[1] != quote["supplier_id"]
        or not _same_money(tooling[2], quote["tooling_cost"])
        or tooling[3] != quote["resolved_date"]
    ):
        _fail(quote, "tooling economics disagree with accepted quote")
    if (
        capex[0] != quote["resolved_date"]
        or capex[1] != "tooling"
        or capex[2] != tooling_id
        or not _same_money(capex[3], quote["tooling_cost"])
        or capex[4] != quote["resolved_date"]
    ):
        _fail(quote, "capex document disagrees with accepted quote")
    term = terms[0]
    if (
        term[0] != quote["materialized_sku"]
        or term[1] != quote["supplier_id"]
        or int(term[2]) != int(quote["moq_units"])
        or int(term[3]) != int(quote["lead_time_days"])
        or abs(float(term[4]) - float(quote["deposit_pct"])) > 1e-9
        or int(term[5]) != int(quote["payment_terms_days"])
        or term[6] != quote["resolved_date"]
        or term[7] != "active"
    ):
        _fail(quote, "SKU-supplier terms disagree with accepted quote")


def _assert_not_materialized(
    conn: duckdb.DuckDBPyConnection, quote: dict[str, Any]
) -> None:
    digest = _quote_digest(quote)
    count = conn.execute(
        "SELECT "
        "(SELECT count(*) FROM catalog.products WHERE product_id = ?), "
        "(SELECT count(*) FROM catalog.skus WHERE sku = ?), "
        "(SELECT count(*) FROM catalog.tooling_assets WHERE tooling_id = ?), "
        "(SELECT count(*) FROM finance.capex WHERE capex_id = ?), "
        "(SELECT count(*) FROM catalog.sku_supplier_terms WHERE quote_id = ?)",
        [
            f"PRD-{digest}",
            f"SKU-{digest}",
            f"TOOL-{digest}",
            f"CPX-PLT-{digest}",
            quote["quote_id"],
        ],
    ).fetchone()
    if count != (0, 0, 0, 0, 0):
        _fail(quote, f"{quote['status']} quote masquerades as materialized")


def _assert_capex_posting(
    conn: duckdb.DuckDBPyConnection, quote: dict[str, Any]
) -> None:
    rows = conn.execute(
        "SELECT journal_id, account_code, debit, credit, causation_type, "
        "       causation_id, correlation_id "
        "FROM finance.gl_entries WHERE ref_type = 'capex' AND ref_id = ? "
        "ORDER BY entry_id",
        [quote["capex_id"]],
    ).fetchall()
    if len(rows) != 2 or len({row[0] for row in rows}) != 1:
        _fail(quote, "tooling capex was not posted exactly once")
    amount = float(quote["tooling_cost"])
    debit = [row for row in rows if row[1] == "1500"]
    cash = [row for row in rows if row[1] == "1000"]
    if (
        len(debit) != 1
        or len(cash) != 1
        or not _same_money(debit[0][2], amount)
        or not _same_money(debit[0][3], 0)
        or not _same_money(cash[0][2], 0)
        or not _same_money(cash[0][3], amount)
        or any(
            row[4] != "schedule"
            or row[5] != quote["capex_id"]
            or row[6] != quote["capex_id"]
            for row in rows
        )
    ):
        _fail(quote, "tooling capex journal economics or causation disagree")


def _assert_capex_cash_bucket(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    cash = conn.execute(
        "SELECT cash_out_capex FROM finance.cash_daily WHERE sim_date = ?",
        [sim_date],
    ).fetchone()
    if cash is None:
        raise StructuralViolation(
            f"supplier quote lifecycle lacks cash rollup on {sim_date}"
        )
    # Multiple workflows can share the capex cash bucket. Derive it from the
    # accounting substance instead of enumerating workflow-specific ref types:
    # a cash journal belongs here when it capitalizes account 1500.
    expected = conn.execute(
        "SELECT coalesce(sum(g.debit - g.credit), 0) "
        "FROM finance.gl_entries g "
        "WHERE g.sim_date = ? AND g.account_code = '1000' "
        "AND EXISTS ("
        "  SELECT 1 FROM finance.gl_entries asset "
        "  WHERE asset.journal_id = g.journal_id "
        "    AND asset.account_code = '1500' "
        "    AND asset.debit > asset.credit"
        ")",
        [sim_date],
    ).fetchone()[0]
    if not _same_money(cash[0], expected):
        raise StructuralViolation(
            f"supplier quote capex cash bucket disagrees on {sim_date}"
        )


def _event_detail(
    quote: dict[str, Any], raw_detail: Any
) -> dict[str, Any]:
    try:
        detail = json.loads(raw_detail) if isinstance(raw_detail, str) else raw_detail
    except (TypeError, ValueError) as exc:
        _fail(quote, "workflow event detail is not valid JSON")
        raise AssertionError("unreachable") from exc
    if not isinstance(detail, dict):
        _fail(quote, "workflow event detail is not an object")
    return detail


def _quote_digest(quote: dict[str, Any]) -> str:
    return sha256(str(quote["quote_id"]).encode("utf-8")).hexdigest()[
        :10
    ].upper()


def _same_money(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return abs(float(left) - float(right)) <= 0.011
    except (TypeError, ValueError):
        return False


def _fail(quote: dict[str, Any], message: str) -> None:
    raise StructuralViolation(
        f"supplier quote lifecycle {quote.get('quote_id')}: {message}"
    )


def rewind_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    """Restore quote lifecycle state changed on ``sim_date``.

    The daily engine rows that could reference a newly materialized SKU must be
    removed before this function runs. A quote created today is removed so the
    supplier negotiation can run again. An older quote acted on today is
    restored to its prior pending state so replay executes the bounded
    authority again instead of reporting ``already_materialized``.
    """
    rows = conn.execute(
        "SELECT quote_id, quote_date, authority_date, resolved_date, supplier_id, "
        "       coalesce(supplier_created_by_quote, false), product_id, "
        "       materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments "
        "WHERE quote_date = ? OR authority_date = ? OR resolved_date = ? "
        "ORDER BY quote_id",
        [sim_date, sim_date, sim_date],
    ).fetchall()

    for (
        quote_id,
        quote_date,
        authority_date,
        resolved_date,
        supplier_id,
        supplier_created,
        product_id,
        sku,
        capex_id,
    ) in rows:
        tooling_id = None
        if product_id:
            product = conn.execute(
                "SELECT tooling_id FROM catalog.products WHERE product_id = ?",
                [product_id],
            ).fetchone()
            tooling_id = product[0] if product else None

        conn.execute(
            "DELETE FROM catalog.sku_supplier_terms WHERE quote_id = ?",
            [quote_id],
        )
        if capex_id:
            conn.execute(
                "DELETE FROM finance.capex WHERE capex_id = ?",
                [capex_id],
            )
        if sku:
            conn.execute("DELETE FROM catalog.skus WHERE sku = ?", [sku])
        if tooling_id:
            conn.execute(
                "DELETE FROM catalog.tooling_assets WHERE tooling_id = ?",
                [tooling_id],
            )
        if product_id:
            conn.execute(
                "DELETE FROM catalog.products WHERE product_id = ?",
                [product_id],
            )

        supplier_has_references = _supplier_has_business_references(
            conn, str(supplier_id)
        )
        retained_created_supplier = bool(
            supplier_created and supplier_has_references
        )
        if supplier_created and not supplier_has_references:
            conn.execute(
                "DELETE FROM catalog.suppliers WHERE supplier_id = ?",
                [supplier_id],
            )

        if quote_date == sim_date:
            conn.execute(
                "DELETE FROM ops.supplier_quote_commitments WHERE quote_id = ?",
                [quote_id],
            )
        elif resolved_date == sim_date and authority_date != sim_date:
            prior = _prior_queued_authority(conn, str(quote_id), sim_date)
            if prior is None:
                raise StructuralViolation(
                    f"supplier quote lifecycle {quote_id}: "
                    "completed quote lacks prior queued authority"
                )
            prior_max, prior_decision_id, prior_authority_date = prior
            conn.execute(
                "UPDATE ops.supplier_quote_commitments "
                "SET status = 'developing', "
                "    reason_code = 'queued_for_development', "
                "    authorized_max_amount = ?, authority_decision_id = ?, "
                "    authority_date = ?, resolved_date = NULL, "
                "    product_id = NULL, materialized_sku = NULL, capex_id = NULL, "
                "    supplier_created_by_quote = ? "
                "WHERE quote_id = ?",
                [
                    prior_max,
                    prior_decision_id,
                    prior_authority_date,
                    retained_created_supplier,
                    quote_id,
                ],
            )
        else:
            prior = _prior_pending_authority(conn, str(quote_id), sim_date)
            prior_reason = prior[0] if prior else "awaiting_capex_authority"
            prior_max = prior[1] if prior else None
            prior_decision_id = prior[2] if prior else None
            prior_authority_date = prior[3] if prior else None
            conn.execute(
                "UPDATE ops.supplier_quote_commitments "
                "SET status = 'pending', reason_code = ?, "
                "    authorized_max_amount = ?, authority_decision_id = ?, "
                "    authority_date = ?, resolved_date = NULL, "
                "    product_id = NULL, materialized_sku = NULL, capex_id = NULL, "
                "    supplier_created_by_quote = ? "
                "WHERE quote_id = ?",
                [
                    prior_reason,
                    prior_max,
                    prior_decision_id,
                    prior_authority_date,
                    retained_created_supplier,
                    quote_id,
                ],
            )


def _prior_queued_authority(
    conn: duckdb.DuckDBPyConnection,
    quote_id: str,
    before_date: date,
) -> tuple[float, str, date] | None:
    row = conn.execute(
        "SELECT "
        "       try_cast(json_extract_string(detail, '$.max_amount') AS DOUBLE), "
        "       causation_id, sim_date "
        "FROM workflow.events "
        "WHERE event_type = 'supplier_quote_authority' "
        "  AND correlation_id = ? AND sim_date < ? "
        "  AND outcome = 'accepted' "
        "  AND reason_code = 'queued_for_development' "
        "ORDER BY sim_date DESC, event_id DESC LIMIT 1",
        [quote_id, before_date],
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0]), str(row[1]), row[2]


def _prior_pending_authority(
    conn: duckdb.DuckDBPyConnection,
    quote_id: str,
    before_date: date,
) -> tuple[str, float | None, str, date] | None:
    """Last earlier recoverable attempt, whose pending state replay must restore."""
    row = conn.execute(
        "SELECT reason_code, "
        "       try_cast(json_extract_string(detail, '$.max_amount') AS DOUBLE), "
        "       causation_id, sim_date "
        "FROM workflow.events "
        "WHERE event_type = 'supplier_quote_authority' "
        "  AND correlation_id = ? AND sim_date < ? "
        "  AND outcome = 'rejected' "
        "  AND reason_code IN ('exceeds_capex_authority', 'cash_blocked') "
        "ORDER BY sim_date DESC, event_id DESC LIMIT 1",
        [quote_id, before_date],
    ).fetchone()
    if row is None:
        return None
    reason, max_amount, decision_id, authority_date = row
    return (
        str(reason),
        float(max_amount) if max_amount is not None else None,
        str(decision_id),
        authority_date,
    )


def _supplier_has_business_references(
    conn: duckdb.DuckDBPyConnection,
    supplier_id: str,
) -> bool:
    """Whether deleting a lifecycle-created supplier would orphan other work."""
    checks = (
        (
            "SELECT count(*) FROM catalog.skus "
            "WHERE primary_supplier_id = ?",
            [supplier_id],
        ),
        (
            "SELECT count(*) FROM catalog.tooling_assets "
            "WHERE supplier_id = ?",
            [supplier_id],
        ),
        (
            "SELECT count(*) FROM catalog.sku_supplier_terms "
            "WHERE supplier_id = ?",
            [supplier_id],
        ),
        (
            "SELECT count(*) FROM ops.purchase_orders WHERE supplier_id = ?",
            [supplier_id],
        ),
        (
            "SELECT count(*) FROM ops.po_requests WHERE supplier_id = ?",
            [supplier_id],
        ),
        (
            "SELECT count(*) FROM ops.inbound_containers WHERE supplier_id = ?",
            [supplier_id],
        ),
    )
    return any(conn.execute(sql, params).fetchone()[0] for sql, params in checks)


__all__ = [
    "assert_consistent",
    "assert_day_commit_consistent",
    "rewind_day",
]
