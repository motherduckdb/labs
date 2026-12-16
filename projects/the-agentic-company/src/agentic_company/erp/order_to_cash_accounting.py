"""O2C-local daily batch posting and signed document-to-journal links."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

import duckdb

from agentic_company.db.bulk import insert_rows
from agentic_company.engine.context import DayContext


def money(value: float) -> float:
    return round(float(value) + 0.0, 2)


@dataclass(frozen=True)
class O2CJournalLink:
    """One document transition's debit-minus-credit contribution to a batch."""

    link_id: str
    sim_date: date
    transition_type: str
    document_type: str
    document_id: str
    causation_type: str
    causation_id: str
    correlation_id: str
    cash_delta: float = 0.0
    ar_delta: float = 0.0
    inventory_delta: float = 0.0
    customer_advance_delta: float = 0.0
    tax_payable_delta: float = 0.0
    dtc_revenue_delta: float = 0.0
    wholesale_revenue_delta: float = 0.0
    shipping_revenue_delta: float = 0.0
    discount_delta: float = 0.0
    returns_delta: float = 0.0
    cogs_delta: float = 0.0
    fee_delta: float = 0.0
    chargeback_delta: float = 0.0
    freight_delta: float = 0.0


def ledger_checkpoint(
    ctx: DayContext,
) -> tuple[int, int, float, dict[str, float], int]:
    return (
        len(ctx.ledger._lines),
        ctx.ledger._seq,
        ctx.ledger.cash_delta,
        dict(ctx.ledger.cash_flow),
        len(ctx.pending_o2c_journal_link_rows),
    )


def restore_ledger(
    ctx: DayContext,
    checkpoint: tuple[int, int, float, dict[str, float], int],
) -> None:
    line_count, sequence, cash_delta, cash_flow, link_count = checkpoint
    del ctx.ledger._lines[line_count:]
    ctx.ledger._seq = sequence
    ctx.ledger.cash_delta = cash_delta
    ctx.ledger.cash_flow.clear()
    ctx.ledger.cash_flow.update(cash_flow)
    del ctx.pending_o2c_journal_link_rows[link_count:]


def _link_row(journal_id: str, link: O2CJournalLink) -> tuple[Any, ...]:
    return (
        link.link_id,
        link.sim_date,
        journal_id,
        link.transition_type,
        link.document_type,
        link.document_id,
        money(link.cash_delta),
        money(link.ar_delta),
        money(link.inventory_delta),
        money(link.customer_advance_delta),
        money(link.tax_payable_delta),
        money(link.dtc_revenue_delta),
        money(link.wholesale_revenue_delta),
        money(link.shipping_revenue_delta),
        money(link.discount_delta),
        money(link.returns_delta),
        money(link.cogs_delta),
        money(link.fee_delta),
        money(link.chargeback_delta),
        money(link.freight_delta),
        link.causation_type,
        link.causation_id,
        link.correlation_id,
    )


_LINK_COLUMNS = [
    "link_id",
    "sim_date",
    "journal_id",
    "transition_type",
    "document_type",
    "document_id",
    "cash_delta",
    "ar_delta",
    "inventory_delta",
    "customer_advance_delta",
    "tax_payable_delta",
    "dtc_revenue_delta",
    "wholesale_revenue_delta",
    "shipping_revenue_delta",
    "discount_delta",
    "returns_delta",
    "cogs_delta",
    "fee_delta",
    "chargeback_delta",
    "freight_delta",
    "causation_type",
    "causation_id",
    "correlation_id",
]


def _insert_journal_link_rows(
    conn: duckdb.DuckDBPyConnection,
    rows: list[tuple[Any, ...]],
) -> None:
    insert_rows(
        conn,
        "finance.o2c_journal_links",
        _LINK_COLUMNS,
        rows,
        chunk_rows=max(2_000, len(rows)),
    )


def insert_journal_links(
    conn: duckdb.DuckDBPyConnection,
    *,
    journal_id: str,
    links: Iterable[O2CJournalLink],
) -> None:
    rows = [_link_row(journal_id, link) for link in links]
    if rows:
        _insert_journal_link_rows(conn, rows)


def flush_journal_links(ctx: DayContext) -> int:
    """Persist the active day's deferred O2C links in one columnar write."""
    rows = ctx.pending_o2c_journal_link_rows
    if not rows:
        return 0
    _insert_journal_link_rows(ctx.conn, rows)
    count = len(rows)
    rows.clear()
    return count


def post_o2c_batch(
    ctx: DayContext,
    *,
    journal_kind: str,
    lines: list[tuple[str, float]],
    memo: str,
    batch_id: str,
    links: Iterable[O2CJournalLink],
    cash_bucket: str | None = None,
) -> str:
    """Post one daily GL batch and its exact signed document contributions."""
    link_list = list(links)
    if not link_list:
        return ""
    journal_id = ctx.ledger.post(
        journal_kind,
        lines,
        memo=memo,
        ref_type="order_to_cash_batch",
        ref_id=batch_id,
        cash_bucket=cash_bucket,
        causation_type="daily_batch",
        causation_id=batch_id,
        correlation_id=f"O2C-{link_list[0].sim_date:%Y%m%d}",
    )
    if ctx.defer_o2c_journal_links:
        ctx.pending_o2c_journal_link_rows.extend(
            _link_row(journal_id, link) for link in link_list
        )
    else:
        insert_journal_links(ctx.conn, journal_id=journal_id, links=link_list)
    return journal_id


__all__ = [
    "O2CJournalLink",
    "flush_journal_links",
    "insert_journal_links",
    "ledger_checkpoint",
    "money",
    "post_o2c_batch",
    "restore_ledger",
]
