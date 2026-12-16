from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import ANY

import pytest

from agentic_company.db.migrate import init_db
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp.order_to_cash import StructuralViolation
from agentic_company.erp.order_to_cash_accounting import flush_journal_links
from agentic_company.erp.order_to_cash_chargebacks import (
    DisputeChargeback,
    OpenChargeback,
    ResolveChargeback,
    dispute_chargebacks,
    open_chargebacks,
    resolve_chargebacks,
)
from agentic_company.erp.order_to_cash_customer_effects import (
    CustomerEffect,
    apply_customer_effects,
)
from agentic_company.erp.order_to_cash_resolution_accounting import (
    ReverseCustomerCredit,
    ReverseCustomerReceipt,
    SupportRefund,
    WholesaleCollection,
    collect_wholesale_receivables,
    issue_support_refunds,
    reverse_customer_credits,
    reverse_customer_receipts,
)
from agentic_company.erp.order_to_cash_returns import (
    ReceiveReturn,
    RequestReturn,
    ResolveReturn,
    receive_returns,
    request_returns,
    resolve_returns,
)
from agentic_company.erp.order_to_cash_integrity import assert_consistent
from agentic_company.state import read_state
from fixtures import seed_fixture_world

DAY = date(2026, 3, 2)


def _world(tmp_path, name: str = "o2c-resolution.duckdb"):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, DAY)
    state = read_state(conn)
    assert state is not None
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, DAY, resolve_params(conn, DAY, persist=False))
    return conn, ctx


def test_empty_daily_resolution_batches_do_not_query(tmp_path):
    conn, ctx = _world(tmp_path, "empty-batches.duckdb")

    class CountingConnection:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.execute_calls = 0

        def execute(self, sql, *args, **kwargs):
            self.execute_calls += 1
            return self.wrapped.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

    counted = CountingConnection(conn)
    ctx.conn = counted

    assert request_returns(ctx, []) == []
    assert receive_returns(ctx, []) == []
    assert resolve_returns(ctx, []) == []
    assert issue_support_refunds(ctx, []) == []
    assert counted.execute_calls == 0
    conn.close()


def _seed_dtc_return_source(conn) -> None:
    conn.execute(
        "INSERT INTO dtc.customers "
        "(customer_id, first_order_date, segment, acquisition_channel, state, "
        "country, lifetime_orders, lifetime_revenue, repeat_propensity, "
        "is_churned, last_order_date) "
        "VALUES ('CUST-RETURN', ?, 'core', 'direct', 'CA', 'US', 1, 100, "
        "0.40, false, ?)",
        [DAY - timedelta(days=10), DAY - timedelta(days=10)],
    )
    conn.execute(
        "INSERT INTO dtc.orders "
        "(order_id, sim_date, customer_id, channel, subtotal, discount_amount, "
        "shipping_revenue, tax, total, status, ship_date) "
        "VALUES ('ORDER-RETURN', ?, 'CUST-RETURN', 'direct', 100, 0, 0, 0, "
        "100, 'shipped', ?)",
        [DAY - timedelta(days=10), DAY - timedelta(days=9)],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, "
        "discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('ITEM-RETURN', 'ORDER-RETURN', ?, 'SKU-0101', 4, 25, "
        "0, 100, 12.92, 0)",
        [DAY - timedelta(days=10)],
    )
    conn.execute(
        "INSERT INTO ops.outbound_shipments "
        "(shipment_id, sim_date, order_id, channel, sku, qty, ship_date, "
        "delivered_date, order_line_id, status, causation_type, causation_id, "
        "correlation_id) "
        "VALUES ('SHIP-RETURN', ?, 'ORDER-RETURN', 'dtc', 'SKU-0101', 4, ?, "
        "?, 'ITEM-RETURN', 'delivered', 'policy', 'dispatch-return', 'ORDER-RETURN')",
        [
            DAY - timedelta(days=9),
            DAY - timedelta(days=9),
            DAY - timedelta(days=5),
        ],
    )


def _seed_wholesale_invoice(
    conn,
    *,
    invoice_id: str = "INV-RESOLUTION",
    order_id: str = "WO-RESOLUTION",
    amount: float = 100.0,
    paid: float = 0.0,
    status: str = "open",
) -> None:
    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, qty_shipped, "
        "unit_price, order_date, requested_ship_date, status) "
        "VALUES (?, ?, 'ACC-001', 'SKU-0101', 10, 10, 10, ?, ?, 'shipped')",
        [
            order_id,
            DAY - timedelta(days=20),
            DAY - timedelta(days=20),
            DAY - timedelta(days=18),
        ],
    )
    conn.execute(
        "INSERT INTO finance.ar_invoices "
        "(invoice_id, sim_date, account_id, wholesale_order_id, invoice_date, "
        "due_date, terms_days, amount, amount_paid, amount_credited, status) "
        "VALUES (?, ?, 'ACC-001', ?, ?, ?, 15, ?, ?, 0, ?)",
        [
            invoice_id,
            DAY - timedelta(days=18),
            order_id,
            DAY - timedelta(days=18),
            DAY,
            amount,
            paid,
            status,
        ],
    )


def _flush(ctx) -> None:
    ctx.ledger.flush(ctx.conn)
    ctx.customers.flush(ctx.conn)


def test_customer_effect_batch_sequences_in_memory_and_replays_exactly(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_dtc_return_source(conn)
    ctx.tick.refresh_customers()
    customer_id = "CUST-RETURN"
    effects = [
        CustomerEffect(
            effect_id=f"CXE-SEQUENCE-{index}",
            sim_date=DAY,
            customer_id=customer_id,
            source_type="test_signal",
            source_id=f"SIGNAL-{index}",
            propensity_delta=delta,
            causation_type="test",
            causation_id=f"CAUSE-{index}",
            correlation_id="SEQUENCE-1",
        )
        for index, delta in ((1, 0.01), (2, -0.02))
    ]

    assert apply_customer_effects(ctx, effects) == [True, True]
    rows = conn.execute(
        "SELECT effect_ordinal, propensity_before, propensity_after "
        "FROM dtc.customer_experience_effects ORDER BY effect_ordinal"
    ).fetchall()
    assert [row[0] for row in rows] == [1, 2]
    assert float(rows[1][1]) == pytest.approx(float(rows[0][2]))
    after = ctx.customers.by_id[customer_id].repeat_propensity
    assert apply_customer_effects(ctx, effects) == [False, False]
    assert ctx.customers.by_id[customer_id].repeat_propensity == after
    assert conn.execute(
        "SELECT count(*) FROM dtc.customer_experience_effects"
    ).fetchone()[0] == 2
    with pytest.raises(ValueError, match="customer effect ID collision"):
        apply_customer_effects(
            ctx,
            [replace(effects[0], correlation_id="DIFFERENT-SEQUENCE")],
        )
    conn.close()


def test_return_lifecycle_refunds_restock_and_customer_effect_are_replay_safe(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    _seed_dtc_return_source(conn)
    ctx.tick.refresh_customers()
    before_inventory = ctx.on_hand["SKU-0101"]

    request = RequestReturn(
        command_id="CMD-RETURN-REQUEST",
        sim_date=DAY,
        return_id="RETURN-1",
        order_id="ORDER-RETURN",
        order_item_id="ITEM-RETURN",
        shipment_id="SHIP-RETURN",
        qty=2,
        reason="didnt_fit",
    )
    assert request_returns(ctx, [request])[0].changed is True
    assert request_returns(ctx, [request])[0].changed is False

    receipt = ReceiveReturn(
        command_id="CMD-RETURN-RECEIVE",
        sim_date=DAY,
        return_id="RETURN-1",
        accepted_qty=2,
        restock=True,
    )
    assert receive_returns(ctx, [receipt])[0].changed is True
    assert receive_returns(ctx, [receipt])[0].changed is False

    ruling = ResolveReturn(
        command_id="CMD-RETURN-REFUND",
        sim_date=DAY,
        return_id="RETURN-1",
        resolution="refunded",
        refund_amount=50,
    )
    assert resolve_returns(ctx, [ruling])[0].changed is True
    assert resolve_returns(ctx, [ruling])[0].changed is False
    _flush(ctx)

    assert conn.execute(
        "SELECT status, accepted_qty, refund_amount, was_restocked, credit_id "
        "FROM dtc.returns WHERE return_id = 'RETURN-1'"
    ).fetchone() == ("refunded", 2, Decimal("50.00"), True, "CC-RETURN-RETURN-1")
    assert ctx.on_hand["SKU-0101"] == before_inventory + 2
    assert conn.execute(
        "SELECT source_type, source_id, credit_type, amount, status "
        "FROM finance.customer_credits WHERE credit_id = 'CC-RETURN-RETURN-1'"
    ).fetchone() == (
        "return",
        "RETURN-1",
        "cash_refund",
        Decimal("50.00"),
        "posted",
    )
    assert conn.execute(
        "SELECT propensity_before, propensity_after "
        "FROM dtc.customer_experience_effects WHERE source_id = 'RETURN-1'"
    ).fetchone() == pytest.approx((0.40, 0.388))
    assert conn.execute(
        "SELECT count(DISTINCT journal_id), count(*) "
        "FROM finance.o2c_journal_links WHERE document_id IN "
        "('RETURN-1', 'CC-RETURN-RETURN-1')"
    ).fetchone() == (2, 2)
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE workflow = 'order_to_cash'"
    ).fetchone()[0] == 0
    conn.close()


def test_return_batch_rejects_over_return_before_any_row_is_written(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_dtc_return_source(conn)
    commands = [
        RequestReturn(
            command_id=f"CMD-RETURN-{index}",
            sim_date=DAY,
            return_id=f"RETURN-{index}",
            order_id="ORDER-RETURN",
            order_item_id="ITEM-RETURN",
            shipment_id="SHIP-RETURN",
            qty=3,
            reason="didnt_fit",
        )
        for index in (1, 2)
    ]
    with pytest.raises(StructuralViolation, match="exceeds shipped quantity"):
        request_returns(ctx, commands)
    assert conn.execute("SELECT count(*) FROM dtc.returns").fetchone()[0] == 0
    conn.close()


def test_return_request_is_rejected_until_actual_delivery(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_dtc_return_source(conn)
    conn.execute(
        "UPDATE ops.outbound_shipments SET status = 'shipped', "
        "delivered_date = NULL WHERE shipment_id = 'SHIP-RETURN'"
    )
    with pytest.raises(StructuralViolation, match="lacks a delivered DTC order line"):
        request_returns(
            ctx,
            [
                RequestReturn(
                    "CMD-PREDELIVERY-RETURN",
                    DAY,
                    "RETURN-PREDELIVERY",
                    "ORDER-RETURN",
                    "ITEM-RETURN",
                    "SHIP-RETURN",
                    1,
                    "arrived_late",
                )
            ],
        )
    assert conn.execute("SELECT count(*) FROM dtc.returns").fetchone()[0] == 0
    conn.close()


def test_requested_return_can_be_rejected_without_credit_or_accounting(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_dtc_return_source(conn)
    request_returns(
        ctx,
        [
            RequestReturn(
                command_id="CMD-RETURN-REQUEST",
                sim_date=DAY,
                return_id="RETURN-REJECT",
                order_id="ORDER-RETURN",
                order_item_id="ITEM-RETURN",
                shipment_id="SHIP-RETURN",
                qty=1,
                reason="outside_policy",
            )
        ],
    )
    resolve_returns(
        ctx,
        [
            ResolveReturn(
                command_id="CMD-RETURN-REJECT",
                sim_date=DAY,
                return_id="RETURN-REJECT",
                resolution="rejected",
            )
        ],
    )
    assert conn.execute(
        "SELECT status, credit_id FROM dtc.returns "
        "WHERE return_id = 'RETURN-REJECT'"
    ).fetchone() == ("rejected", None)
    assert conn.execute("SELECT count(*) FROM finance.customer_credits").fetchone()[0] == 0
    conn.close()


def test_discounted_partial_return_cannot_refund_gross_price_or_excess_tax(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_dtc_return_source(conn)
    conn.execute(
        "UPDATE dtc.order_items SET discount_amount = 20, line_total = 80, "
        "tax_amount = 8 WHERE order_item_id = 'ITEM-RETURN'"
    )
    request_returns(
        ctx,
        [
            RequestReturn(
                "CMD-RETURN-REQUEST",
                DAY,
                "RETURN-DISCOUNTED",
                "ORDER-RETURN",
                "ITEM-RETURN",
                "SHIP-RETURN",
                2,
                "didnt_fit",
            )
        ],
    )
    receive_returns(
        ctx,
        [ReceiveReturn("CMD-RETURN-RECEIVE", DAY, "RETURN-DISCOUNTED", 2, False)],
    )
    with pytest.raises(StructuralViolation, match="exceeds accepted value"):
        resolve_returns(
            ctx,
            [
                ResolveReturn(
                    "CMD-RETURN-REFUND",
                    DAY,
                    "RETURN-DISCOUNTED",
                    "refunded",
                    refund_amount=50,
                    tax_amount=4,
                )
            ],
        )
    with pytest.raises(StructuralViolation, match="exceeds accepted value"):
        resolve_returns(
            ctx,
            [
                ResolveReturn(
                    "CMD-RETURN-TAX",
                    DAY,
                    "RETURN-DISCOUNTED",
                    "refunded",
                    refund_amount=45,
                    tax_amount=5,
                )
            ],
        )
    assert conn.execute(
        "SELECT status, credit_id FROM dtc.returns "
        "WHERE return_id = 'RETURN-DISCOUNTED'"
    ).fetchone() == ("received", None)
    assert conn.execute("SELECT count(*) FROM finance.customer_credits").fetchone()[0] == 0
    conn.close()


def test_refunded_return_replay_validates_tax_against_linked_credit(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_dtc_return_source(conn)
    ctx.tick.refresh_customers()
    conn.execute(
        "UPDATE dtc.order_items SET tax_amount = 4 "
        "WHERE order_item_id = 'ITEM-RETURN'"
    )
    request_returns(
        ctx,
        [
            RequestReturn(
                "CMD-RETURN-REQUEST",
                DAY,
                "RETURN-TAX-REPLAY",
                "ORDER-RETURN",
                "ITEM-RETURN",
                "SHIP-RETURN",
                2,
                "didnt_fit",
            )
        ],
    )
    receive_returns(
        ctx,
        [ReceiveReturn("CMD-RETURN-RECEIVE", DAY, "RETURN-TAX-REPLAY", 2, False)],
    )
    ruling = ResolveReturn(
        "CMD-RETURN-REFUND",
        DAY,
        "RETURN-TAX-REPLAY",
        "refunded",
        refund_amount=52,
        tax_amount=2,
    )
    resolve_returns(ctx, [ruling])

    with pytest.raises(ValueError, match="changed linked credit"):
        resolve_returns(ctx, [replace(ruling, tax_amount=1)])
    assert conn.execute(
        "SELECT amount, tax_amount FROM finance.customer_credits "
        "WHERE credit_id = 'CC-RETURN-RETURN-TAX-REPLAY'"
    ).fetchone() == (Decimal("52.00"), Decimal("2.00"))
    conn.close()


def test_wholesale_collection_and_exact_reversal_reopen_invoice(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_wholesale_invoice(conn)
    collection = WholesaleCollection(
        command_id="CMD-COLLECT",
        sim_date=DAY,
        invoice_id="INV-RESOLUTION",
        amount=100,
    )
    assert collect_wholesale_receivables(ctx, [collection])[0].changed is True
    assert collect_wholesale_receivables(ctx, [collection])[0].changed is False
    _flush(ctx)
    original = conn.execute(
        "SELECT receipt_id, journal_id FROM finance.customer_receipts"
    ).fetchone()

    reversal = ReverseCustomerReceipt(
        command_id="CMD-COLLECT-REVERSE",
        sim_date=DAY,
        receipt_id=original[0],
    )
    assert reverse_customer_receipts(ctx, [reversal])[0].changed is True
    assert reverse_customer_receipts(ctx, [reversal])[0].changed is False
    _flush(ctx)

    assert conn.execute(
        "SELECT amount_paid, status FROM finance.ar_invoices "
        "WHERE invoice_id = 'INV-RESOLUTION'"
    ).fetchone() == (Decimal("0.00"), "open")
    assert conn.execute(
        "SELECT receipt_id, status, reverses_receipt_id, journal_id "
        "FROM finance.customer_receipts ORDER BY receipt_type"
    ).fetchall() == [
        (
            "CR-REV-CR-WS-INV-RESOLUTION-20260302",
            "posted",
            "CR-WS-INV-RESOLUTION-20260302",
            ANY,
        ),
        ("CR-WS-INV-RESOLUTION-20260302", "reversed", None, original[1]),
    ]
    deltas = conn.execute(
        "SELECT sum(cash_delta), sum(ar_delta) FROM finance.o2c_journal_links "
        "WHERE document_id IN ('CR-WS-INV-RESOLUTION-20260302', "
        "'CR-REV-CR-WS-INV-RESOLUTION-20260302')"
    ).fetchone()
    assert deltas == (Decimal("0.00"), Decimal("0.00"))
    conn.close()


def test_deferred_links_preserve_same_day_replay_and_reversal_semantics(
    tmp_path,
):
    def exercise(name: str, *, deferred: bool):
        conn, ctx = _world(tmp_path, name)
        ctx.defer_o2c_journal_links = deferred
        _seed_wholesale_invoice(conn)
        conn.execute(
            "INSERT INTO cx.support_tickets "
            "(ticket_id, sim_date, customer_id, order_id, status, "
            "refund_issued, refund_amount) "
            "VALUES ('TICKET-DEFER', ?, NULL, NULL, 'resolved', true, 35)",
            [DAY],
        )

        collection = WholesaleCollection(
            "CMD-DEFER-COLLECT", DAY, "INV-RESOLUTION", 100
        )
        assert collect_wholesale_receivables(ctx, [collection])[0].changed
        assert not collect_wholesale_receivables(ctx, [collection])[0].changed
        receipt_reversal = ReverseCustomerReceipt(
            "CMD-DEFER-RECEIPT-REV",
            DAY,
            "CR-WS-INV-RESOLUTION-20260302",
        )
        assert reverse_customer_receipts(ctx, [receipt_reversal])[0].changed
        assert not reverse_customer_receipts(ctx, [receipt_reversal])[0].changed

        refund = SupportRefund(
            "CMD-DEFER-REFUND", DAY, "TICKET-DEFER", 35
        )
        assert issue_support_refunds(ctx, [refund])[0].changed
        assert not issue_support_refunds(ctx, [refund])[0].changed
        credit_reversal = ReverseCustomerCredit(
            "CMD-DEFER-CREDIT-REV", DAY, "CC-SUPPORT-TICKET-DEFER"
        )
        assert reverse_customer_credits(ctx, [credit_reversal])[0].changed
        assert not reverse_customer_credits(ctx, [credit_reversal])[0].changed

        flush_journal_links(ctx)
        ctx.ledger.flush(conn)
        assert ctx.pending_o2c_journal_link_rows == []
        assert_consistent(conn)

        signatures = {}
        for table in (
            "finance.customer_receipts",
            "finance.customer_credits",
            "finance.o2c_journal_links",
            "finance.gl_entries",
            "finance.ar_invoices",
        ):
            columns = [
                row[0]
                for row in conn.execute(
                    f"DESCRIBE SELECT * FROM {table}"
                ).fetchall()
            ]
            expression = f"hash({', '.join(columns)})"
            signatures[table] = conn.execute(
                f"SELECT count(*), bit_xor({expression}) FROM {table}"
            ).fetchone()
        conn.close()
        return signatures

    immediate = exercise("immediate-links.duckdb", deferred=False)
    deferred = exercise("deferred-links.duckdb", deferred=True)
    assert deferred == immediate


def test_collection_and_receipt_reversal_replays_reject_identity_collisions(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    _seed_wholesale_invoice(conn)
    collection = WholesaleCollection(
        "CMD-COLLECT",
        DAY,
        "INV-RESOLUTION",
        100,
        causation_id="AR-DUE-INV-RESOLUTION",
        correlation_id="INV-RESOLUTION",
    )
    collect_wholesale_receivables(ctx, [collection])
    with pytest.raises(ValueError, match="customer receipt ID collision"):
        collect_wholesale_receivables(
            ctx, [replace(collection, causation_id="DIFFERENT-SCHEDULE")]
        )

    reversal = ReverseCustomerReceipt(
        "CMD-COLLECT-REVERSE",
        DAY,
        "CR-WS-INV-RESOLUTION-20260302",
        causation_id="REVERSE-ORIGINAL",
    )
    reverse_customer_receipts(ctx, [reversal])
    with pytest.raises(ValueError, match="receipt reversal ID collision"):
        reverse_customer_receipts(
            ctx, [replace(reversal, correlation_id="DIFFERENT-CORRELATION")]
        )
    assert conn.execute(
        "SELECT count(*) FROM finance.customer_receipts"
    ).fetchone()[0] == 2
    conn.close()


def test_collection_batch_is_atomic_when_one_invoice_is_overpaid(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_wholesale_invoice(conn)
    _seed_wholesale_invoice(
        conn, invoice_id="INV-OTHER", order_id="WO-OTHER", amount=50
    )
    commands = [
        WholesaleCollection("CMD-COLLECT-1", DAY, "INV-RESOLUTION", 100),
        WholesaleCollection("CMD-COLLECT-2", DAY, "INV-OTHER", 51),
    ]
    with pytest.raises(StructuralViolation, match="exceeds open balance"):
        collect_wholesale_receivables(ctx, commands)
    assert conn.execute("SELECT count(*) FROM finance.customer_receipts").fetchone()[0] == 0
    assert conn.execute(
        "SELECT sum(amount_paid) FROM finance.ar_invoices"
    ).fetchone()[0] == Decimal("0.00")
    conn.close()


def test_support_refund_is_an_explicit_credit_and_exactly_reversible(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "INSERT INTO cx.support_tickets "
        "(ticket_id, sim_date, customer_id, order_id, status, refund_issued, "
        "refund_amount) VALUES ('TICKET-1', ?, NULL, NULL, 'resolved', true, 35)",
        [DAY],
    )
    refund = SupportRefund("CMD-SUPPORT-REFUND", DAY, "TICKET-1", 35)
    assert issue_support_refunds(ctx, [refund])[0].changed is True
    assert issue_support_refunds(ctx, [refund])[0].changed is False
    _flush(ctx)

    reverse = ReverseCustomerCredit(
        "CMD-SUPPORT-REVERSE", DAY, "CC-SUPPORT-TICKET-1"
    )
    assert reverse_customer_credits(ctx, [reverse])[0].changed is True
    assert reverse_customer_credits(ctx, [reverse])[0].changed is False
    _flush(ctx)
    assert conn.execute(
        "SELECT credit_id, status, reverses_credit_id FROM finance.customer_credits "
        "ORDER BY credit_type"
    ).fetchall() == [
        ("CC-SUPPORT-TICKET-1", "reversed", None),
        (
            "CC-REV-CC-SUPPORT-TICKET-1",
            "posted",
            "CC-SUPPORT-TICKET-1",
        ),
    ]
    assert conn.execute(
        "SELECT sum(cash_delta), sum(returns_delta) "
        "FROM finance.o2c_journal_links"
    ).fetchone() == (Decimal("0.00"), Decimal("0.00"))
    conn.close()


def test_support_refund_batch_preserves_order_replay_and_collision_atomicity(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "INSERT INTO cx.support_tickets "
        "(ticket_id, sim_date, customer_id, order_id, status, refund_issued, "
        "refund_amount) VALUES "
        "('TICKET-BATCH-1', ?, NULL, NULL, 'resolved', true, 21), "
        "('TICKET-BATCH-2', ?, NULL, NULL, 'resolved', true, 22), "
        "('TICKET-BATCH-3', ?, NULL, NULL, 'resolved', true, 23), "
        "('TICKET-BATCH-4', ?, NULL, NULL, 'resolved', true, 24)",
        [DAY, DAY, DAY, DAY],
    )
    replay = SupportRefund(
        "CMD-SUPPORT-BATCH-2",
        DAY,
        "TICKET-BATCH-2",
        22,
        causation_id="SUPPORT-RULING-BATCH-2",
    )
    assert issue_support_refunds(ctx, [replay])[0].changed is True

    results = issue_support_refunds(
        ctx,
        [
            SupportRefund("CMD-SUPPORT-BATCH-1", DAY, "TICKET-BATCH-1", 21),
            replay,
            SupportRefund("CMD-SUPPORT-BATCH-3", DAY, "TICKET-BATCH-3", 23),
        ],
    )
    assert [result.document_id for result in results] == [
        "CC-SUPPORT-TICKET-BATCH-1",
        "CC-SUPPORT-TICKET-BATCH-2",
        "CC-SUPPORT-TICKET-BATCH-3",
    ]
    assert [result.changed for result in results] == [True, False, True]

    with pytest.raises(ValueError, match="customer credit ID collision"):
        issue_support_refunds(
            ctx,
            [
                SupportRefund(
                    "CMD-SUPPORT-BATCH-4", DAY, "TICKET-BATCH-4", 24
                ),
                replace(replay, causation_id="DIFFERENT-RULING"),
            ],
        )
    assert conn.execute(
        "SELECT count(*) FROM finance.customer_credits"
    ).fetchone()[0] == 3
    assert conn.execute(
        "SELECT count(*) FROM finance.customer_credits "
        "WHERE credit_id = 'CC-SUPPORT-TICKET-BATCH-4'"
    ).fetchone()[0] == 0
    conn.close()


def test_support_credit_and_reversal_replays_reject_identity_collisions(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "INSERT INTO cx.support_tickets "
        "(ticket_id, sim_date, customer_id, order_id, status, refund_issued, "
        "refund_amount) VALUES ('TICKET-1', ?, NULL, NULL, 'resolved', true, 35)",
        [DAY],
    )
    refund = SupportRefund(
        "CMD-SUPPORT-REFUND",
        DAY,
        "TICKET-1",
        35,
        causation_id="SUPPORT-RULING-TICKET-1",
        correlation_id="TICKET-1",
    )
    issue_support_refunds(ctx, [refund])
    with pytest.raises(ValueError, match="customer credit ID collision"):
        issue_support_refunds(
            ctx, [replace(refund, causation_id="DIFFERENT-RULING")]
        )

    reversal = ReverseCustomerCredit(
        "CMD-SUPPORT-REVERSE",
        DAY,
        "CC-SUPPORT-TICKET-1",
        causation_id="REVERSE-SUPPORT-CREDIT",
    )
    reverse_customer_credits(ctx, [reversal])
    with pytest.raises(ValueError, match="credit reversal ID collision"):
        reverse_customer_credits(
            ctx, [replace(reversal, correlation_id="DIFFERENT-CORRELATION")]
        )
    assert conn.execute(
        "SELECT count(*) FROM finance.customer_credits"
    ).fetchone()[0] == 2
    conn.close()


def test_chargeback_dispute_upheld_credits_ar_and_reversal_restores_ar(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_wholesale_invoice(conn)
    opened = OpenChargeback(
        "CMD-CB-OPEN",
        DAY,
        "CB-1",
        "INV-RESOLUTION",
        "WO-RESOLUTION",
        "ACC-001",
        "short_shipment",
        70,
    )
    assert open_chargebacks(ctx, [opened])[0].changed is True
    assert open_chargebacks(ctx, [opened])[0].changed is False
    disputed = DisputeChargeback("CMD-CB-DISPUTE", DAY, "CB-1")
    assert dispute_chargebacks(ctx, [disputed])[0].changed is True
    assert dispute_chargebacks(ctx, [disputed])[0].changed is False
    ruling = ResolveChargeback("CMD-CB-UPHELD", DAY, "CB-1", "upheld", 70)
    assert resolve_chargebacks(ctx, [ruling])[0].changed is True
    assert resolve_chargebacks(ctx, [ruling])[0].changed is False
    _flush(ctx)

    assert conn.execute(
        "SELECT status, resolution_amount, credit_id FROM wholesale.chargebacks "
        "WHERE chargeback_id = 'CB-1'"
    ).fetchone() == ("upheld", Decimal("70.00"), "CC-CB-CB-1-AR")
    assert conn.execute(
        "SELECT amount_credited, status FROM finance.ar_invoices "
        "WHERE invoice_id = 'INV-RESOLUTION'"
    ).fetchone() == (Decimal("70.00"), "partially_paid")

    reversal = ReverseCustomerCredit(
        "CMD-CB-CREDIT-REVERSE", DAY, "CC-CB-CB-1-AR"
    )
    reverse_customer_credits(ctx, [reversal])
    _flush(ctx)
    assert conn.execute(
        "SELECT amount_credited, status FROM finance.ar_invoices "
        "WHERE invoice_id = 'INV-RESOLUTION'"
    ).fetchone() == (Decimal("0.00"), "open")
    assert conn.execute(
        "SELECT sum(ar_delta), sum(chargeback_delta) "
        "FROM finance.o2c_journal_links WHERE document_id LIKE '%CB-1-AR'"
    ).fetchone() == (Decimal("0.00"), Decimal("0.00"))
    conn.close()


def test_terminal_chargeback_replay_requires_same_resolution_amount(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_wholesale_invoice(conn)
    open_chargebacks(
        ctx,
        [
            OpenChargeback(
                "CMD-CB-OPEN",
                DAY,
                "CB-1",
                "INV-RESOLUTION",
                "WO-RESOLUTION",
                "ACC-001",
                "short_shipment",
                70,
            )
        ],
    )
    ruling = ResolveChargeback("CMD-CB-ACCEPT", DAY, "CB-1", "accepted", 60)
    resolve_chargebacks(ctx, [ruling])
    with pytest.raises(ValueError, match="changed amount"):
        resolve_chargebacks(ctx, [replace(ruling, amount=59)])

    _seed_wholesale_invoice(
        conn, invoice_id="INV-REVERSED", order_id="WO-REVERSED"
    )
    open_chargebacks(
        ctx,
        [
            OpenChargeback(
                "CMD-CB-OPEN-REVERSED",
                DAY,
                "CB-REVERSED",
                "INV-REVERSED",
                "WO-REVERSED",
                "ACC-001",
                "short_shipment",
                20,
            )
        ],
    )
    dispute_chargebacks(
        ctx, [DisputeChargeback("CMD-CB-DISPUTE-REVERSED", DAY, "CB-REVERSED")]
    )
    reversed_ruling = ResolveChargeback(
        "CMD-CB-REVERSED", DAY, "CB-REVERSED", "reversed"
    )
    resolve_chargebacks(ctx, [reversed_ruling])
    with pytest.raises(StructuralViolation, match="must have zero amount"):
        resolve_chargebacks(ctx, [replace(reversed_ruling, amount=1)])
    conn.close()


def test_chargeback_cannot_skip_dispute_or_open_without_invoice(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_wholesale_invoice(conn)
    with pytest.raises(StructuralViolation, match="invalid invoice/order/account"):
        open_chargebacks(
            ctx,
            [
                OpenChargeback(
                    "CMD-CB-BAD",
                    DAY,
                    "CB-BAD",
                    "INV-MISSING",
                    "WO-RESOLUTION",
                    "ACC-001",
                    "unfulfilled",
                    10,
                )
            ],
        )
    open_chargebacks(
        ctx,
        [
            OpenChargeback(
                "CMD-CB-OPEN",
                DAY,
                "CB-1",
                "INV-RESOLUTION",
                "WO-RESOLUTION",
                "ACC-001",
                "short_shipment",
                10,
            )
        ],
    )
    with pytest.raises(StructuralViolation, match="cannot move open -> upheld"):
        resolve_chargebacks(
            ctx, [ResolveChargeback("CMD-CB-UPHELD", DAY, "CB-1", "upheld", 10)]
        )
    assert conn.execute(
        "SELECT status FROM wholesale.chargebacks WHERE chargeback_id = 'CB-1'"
    ).fetchone() == ("open",)
    assert conn.execute("SELECT count(*) FROM finance.customer_credits").fetchone()[0] == 0
    conn.close()


def test_chargeback_claim_cannot_exceed_its_affected_invoice(tmp_path):
    conn, ctx = _world(tmp_path)
    _seed_wholesale_invoice(conn, amount=100)
    with pytest.raises(StructuralViolation, match="exceeds invoice amount"):
        open_chargebacks(
            ctx,
            [
                OpenChargeback(
                    "CMD-CB-OVERCLAIM",
                    DAY,
                    "CB-OVERCLAIM",
                    "INV-RESOLUTION",
                    "WO-RESOLUTION",
                    "ACC-001",
                    "short_shipment",
                    101,
                )
            ],
        )
    assert conn.execute("SELECT count(*) FROM wholesale.chargebacks").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize(
    ("prepare", "invoke"),
    [
        (
            lambda conn: _seed_dtc_return_source(conn),
            lambda ctx: request_returns(
                ctx,
                [
                    RequestReturn(
                        "CMD-WRONG-DAY",
                        DAY + timedelta(days=1),
                        "RETURN-WRONG",
                        "ORDER-RETURN",
                        "ITEM-RETURN",
                        "SHIP-RETURN",
                        1,
                        "didnt_fit",
                    )
                ],
            ),
        ),
        (
            lambda conn: _seed_wholesale_invoice(conn),
            lambda ctx: collect_wholesale_receivables(
                ctx,
                [
                    WholesaleCollection(
                        "CMD-WRONG-DAY",
                        DAY + timedelta(days=1),
                        "INV-RESOLUTION",
                        10,
                    )
                ],
            ),
        ),
        (
            lambda conn: _seed_wholesale_invoice(conn),
            lambda ctx: open_chargebacks(
                ctx,
                [
                    OpenChargeback(
                        "CMD-WRONG-DAY",
                        DAY + timedelta(days=1),
                        "CB-WRONG",
                        "INV-RESOLUTION",
                        "WO-RESOLUTION",
                        "ACC-001",
                        "short_shipment",
                        10,
                    )
                ],
            ),
        ),
    ],
)
def test_wrong_day_batches_fail_before_mutation(tmp_path, prepare, invoke):
    conn, ctx = _world(tmp_path)
    prepare(conn)
    before = {
        "returns": conn.execute("SELECT count(*) FROM dtc.returns").fetchone()[0],
        "receipts": conn.execute(
            "SELECT count(*) FROM finance.customer_receipts"
        ).fetchone()[0],
        "chargebacks": conn.execute(
            "SELECT count(*) FROM wholesale.chargebacks"
        ).fetchone()[0],
    }
    with pytest.raises(StructuralViolation, match="active day"):
        invoke(ctx)
    after = {
        "returns": conn.execute("SELECT count(*) FROM dtc.returns").fetchone()[0],
        "receipts": conn.execute(
            "SELECT count(*) FROM finance.customer_receipts"
        ).fetchone()[0],
        "chargebacks": conn.execute(
            "SELECT count(*) FROM wholesale.chargebacks"
        ).fetchone()[0],
    }
    assert after == before
    assert ctx.ledger.line_count == 0
    conn.close()


def test_wrong_day_credit_reversal_fails_before_original_status_changes(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "INSERT INTO cx.support_tickets "
        "(ticket_id, sim_date, status, refund_issued, refund_amount) "
        "VALUES ('TICKET-1', ?, 'resolved', true, 35)",
        [DAY],
    )
    issue_support_refunds(
        ctx, [SupportRefund("CMD-SUPPORT-REFUND", DAY, "TICKET-1", 35)]
    )
    with pytest.raises(StructuralViolation, match="active day"):
        reverse_customer_credits(
            ctx,
            [
                ReverseCustomerCredit(
                    "CMD-WRONG-DAY",
                    DAY + timedelta(days=1),
                    "CC-SUPPORT-TICKET-1",
                )
            ],
        )
    assert conn.execute(
        "SELECT status FROM finance.customer_credits "
        "WHERE credit_id = 'CC-SUPPORT-TICKET-1'"
    ).fetchone() == ("posted",)
    assert conn.execute(
        "SELECT count(*) FROM finance.customer_credits"
    ).fetchone()[0] == 1
    conn.close()
