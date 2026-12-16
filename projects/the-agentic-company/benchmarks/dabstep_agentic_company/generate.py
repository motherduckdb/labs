"""Generate the Agentic Company DABstep-style benchmark from the public snapshot."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb


ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "company_for_analysis.duckdb"
OUTPUT_PATH = Path(__file__).with_name("questions.jsonl")
MARKDOWN_PATH = Path(__file__).with_name("questions.md")
MANIFEST_PATH = Path(__file__).with_name("manifest.json")
CONTRACTS_PATH = Path(__file__).with_name("contracts.jsonl")
SEMANTIC_TEST_PATH = ROOT / "tests" / "test_dabstep_benchmark_semantics.py"
SNAPSHOT_CUTOFF = "2026-07-31"
PUBLIC_CONTEXT = [
    "benchmarks/dabstep_agentic_company/manual.md",
]

CONTRACT_SECTIONS = {
    "population",
    "time",
    "authority",
    "measure",
    "aggregation",
    "ranking",
    "answer",
    "gold",
}


@dataclass(frozen=True)
class Task:
    task_id: str
    topic_id: str
    topic: str
    level: str
    question: str
    guidelines: str
    answer_criteria: dict[str, Any]
    source_tables: tuple[str, ...]
    answer_sql: str


def number_criteria(decimals: int) -> dict[str, Any]:
    tolerance = 0 if decimals == 0 else 10 ** (-decimals)
    return {
        "type": "number",
        "decimals": decimals,
        "comparison": "numeric",
        "tolerance": tolerance,
        "shape": "integer" if decimals == 0 else f"fixed-point with {decimals} decimals",
    }


def string_criteria() -> dict[str, Any]:
    return {
        "type": "string",
        "comparison": "case-insensitive normalized string; punctuation and extra whitespace ignored; fuzzy similarity > 0.95",
        "shape": "one concise label",
    }


def list_criteria(decimals: int, *, ordered: bool = False) -> dict[str, Any]:
    return {
        "type": "list[string]",
        "delimiter": ",",
        "order_sensitive": ordered,
        "comparison": (
            "case-insensitive normalized label components and numeric value components; "
            "exact element count"
        ),
        "empty_answer": "",
        "element_type": "label:number",
        "decimals": decimals,
        "tolerance": 0 if decimals == 0 else 10 ** (-decimals) / 2,
        "shape": "comma-separated {label}:{number} pairs without brackets",
    }


def pair_criteria(decimals: int, *, numeric_label: bool = False) -> dict[str, Any]:
    return {
        "type": "number:number" if numeric_label else "label:number",
        "delimiter": ":",
        "decimals": decimals,
        "comparison": "normalized left component and numeric right component",
        "tolerance": 0 if decimals == 0 else 10 ** (-decimals),
        "shape": "{left}:{number}",
    }


def triple_criteria(decimals: int) -> dict[str, Any]:
    return {
        "type": "label:label:number",
        "delimiter": ":",
        "decimals": decimals,
        "comparison": "normalized label components and numeric final component",
        "tolerance": 0 if decimals == 0 else 10 ** (-decimals),
        "shape": "{label}:{label}:{number}",
    }


def number_guidelines(decimals: int) -> str:
    return (
        f"Answer must be just a number rounded to {decimals} decimal"
        f"{'s' if decimals != 1 else ''}. Do not include a currency or percent sign. "
        "If the question does not have a relevant or applicable answer, respond with 'Not Applicable'."
    )


def integer_guidelines() -> str:
    return (
        "Answer must be just a whole number with no decimal places. "
        "If the question does not have a relevant or applicable answer, respond with 'Not Applicable'."
    )


def string_guidelines(label: str = "label") -> str:
    return (
        f"Answer must be just the {label}, with no explanation. "
        "If the question does not have a relevant or applicable answer, respond with 'Not Applicable'."
    )


def list_guidelines(decimals: int, left: str, *, ordered: bool = False) -> str:
    order = " Keep the requested order." if ordered else " Element order is ignored by scoring."
    precision = (
        "a whole number with no decimal places"
        if decimals == 0
        else f"rounded to {decimals} decimal{'s' if decimals != 1 else ''}"
    )
    return (
        f"Answer must be a comma-separated list of {{{left}}}:{{value}} pairs, with every value "
        f"{precision}; for example: A:12.34, B:5.67. Do not include brackets or a currency or "
        "percent sign. If the answer is an empty list, reply with an empty string."
        f"{order} If the question does not have a relevant or applicable answer, respond with "
        "'Not Applicable'."
    )


def pair_guidelines(decimals: int, left: str, *, numeric_left: bool = False) -> str:
    shape = "{number}:{value}" if numeric_left else f"{{{left}}}:{{value}}"
    precision = (
        "a whole number with no decimal places"
        if decimals == 0
        else f"rounded to {decimals} decimal{'s' if decimals != 1 else ''}"
    )
    return (
        f"Answer must be just {shape}, with value {precision}; "
        "do not include a currency or percent sign. "
        "If the question does not have a relevant or applicable answer, respond with 'Not Applicable'."
    )


def triple_guidelines(decimals: int, first: str, second: str) -> str:
    precision = (
        "a whole number with no decimal places"
        if decimals == 0
        else f"rounded to {decimals} decimal{'s' if decimals != 1 else ''}"
    )
    return (
        f"Answer must be just {{{first}}}:{{{second}}}:{{value}}, with value {precision}; "
        "do not include a currency or percent sign. "
        "If the question does not have a relevant or applicable answer, respond with 'Not Applicable'."
    )


TASKS = [
    # 01 — Product portfolio and unit economics
    Task(
        "AC-001",
        "T01",
        "Product portfolio and unit economics",
        "easy",
        "As of 2026-07-31, how many SKUs had launched and were active?",
        integer_guidelines(),
        number_criteria(0),
        ("catalog.skus",),
        """
        SELECT CAST(count(*) AS VARCHAR) AS answer
        FROM catalog.skus
        WHERE is_active
          AND launch_date <= DATE '2026-07-31'
          AND (discontinued_date IS NULL OR discontinued_date > DATE '2026-07-31')
        """,
    ),
    Task(
        "AC-002",
        "T01",
        "Product portfolio and unit economics",
        "hard",
        "As of 2026-07-31, which product produced the most net realized contribution from commerce initiated during 2026 H1? Break ties alphabetically by product name.",
        pair_guidelines(2, "product_name"),
        pair_criteria(2),
        (
            "catalog.products",
            "catalog.skus",
            "dtc.orders",
            "dtc.order_items",
            "dtc.returns",
            "finance.customer_credits",
            "wholesale.wholesale_shipments",
            "wholesale.wholesale_orders",
            "wholesale.wholesale_order_items",
            "wholesale.chargebacks",
        ),
        """
        WITH return_events AS (
            SELECT r.return_id, r.order_item_id,
                   sum(CASE WHEN c.credit_type = 'reversal' THEN -(c.amount - c.tax_amount)
                            ELSE c.amount - c.tax_amount END) AS merchandise_refunds,
                   CASE WHEN r.was_restocked AND r.status = 'refunded'
                                  AND r.resolved_date <= DATE '2026-07-31'
                        THEN r.accepted_qty ELSE 0 END AS restocked_qty
            FROM dtc.returns r
            LEFT JOIN finance.customer_credits c
              ON c.source_type = 'return' AND c.source_id = r.return_id
             AND c.credit_date <= DATE '2026-07-31'
            GROUP BY r.return_id, r.order_item_id, r.was_restocked, r.status,
                     r.resolved_date, r.accepted_qty
        ), return_adjustments AS (
            SELECT order_item_id, sum(merchandise_refunds) AS merchandise_refunds,
                   sum(restocked_qty) AS restocked_qty
            FROM return_events
            GROUP BY order_item_id
        ), dtc_contribution AS (
            SELECT p.product_id, p.name,
                   sum(i.line_total - i.qty * i.unit_cost
                       - coalesce(r.merchandise_refunds, 0)
                       + coalesce(r.restocked_qty, 0) * i.unit_cost) AS contribution
            FROM dtc.orders o
            JOIN dtc.order_items i USING (order_id)
            JOIN catalog.skus s USING (sku)
            JOIN catalog.products p USING (product_id)
            LEFT JOIN return_adjustments r USING (order_item_id)
            WHERE o.status = 'shipped'
              AND o.sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND o.ship_date <= DATE '2026-07-31'
            GROUP BY p.product_id, p.name
        ), wholesale_contribution AS (
            SELECT p.product_id, p.name,
                   sum(ws.qty_shipped * (wi.unit_price - s.unit_cost)) AS contribution
            FROM wholesale.wholesale_shipments ws
            JOIN wholesale.wholesale_order_items wi USING (wholesale_order_item_id)
            JOIN catalog.skus s ON s.sku = ws.sku
            JOIN catalog.products p USING (product_id)
            JOIN wholesale.wholesale_orders wo
              ON wo.wholesale_order_id = ws.wholesale_order_id
            WHERE wo.order_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND ws.ship_date <= DATE '2026-07-31'
            GROUP BY p.product_id, p.name
        ), wholesale_leakage AS (
            SELECT p.product_id,
                   sum(CASE WHEN c.credit_type = 'reversal' THEN -c.amount ELSE c.amount END) AS leakage
            FROM wholesale.chargebacks cb
            JOIN wholesale.wholesale_orders wo USING (wholesale_order_id)
            JOIN catalog.skus s USING (sku)
            JOIN catalog.products p USING (product_id)
            JOIN finance.customer_credits c
              ON c.source_type = 'chargeback' AND c.source_id = cb.chargeback_id
             AND c.credit_date <= DATE '2026-07-31'
            WHERE wo.order_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY p.product_id
        ), totals AS (
            SELECT coalesce(d.name, w.name) AS name,
                   coalesce(d.contribution, 0) + coalesce(w.contribution, 0)
                   - coalesce(l.leakage, 0) AS contribution
            FROM dtc_contribution d
            FULL OUTER JOIN wholesale_contribution w USING (product_id, name)
            LEFT JOIN wholesale_leakage l USING (product_id)
        )
        SELECT name || ':' || printf('%.2f', contribution) AS answer
        FROM totals
        ORDER BY contribution DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-003",
        "T01",
        "Product portfolio and unit economics",
        "hard",
        "If every active primary supplier with reliability below 0.90 stopped accepting new business after 2026-07-31, which SKU would put the most August–September 2026 forecast list gross profit at risk? Break ties by SKU.",
        pair_guidelines(2, "sku"),
        pair_criteria(2),
        (
            "catalog.skus",
            "catalog.suppliers",
            "comms.forecasts",
        ),
        """
        WITH latest_forecasts AS (
            SELECT sku, forecast_month, forecast_units
            FROM comms.forecasts
            WHERE sku IS NOT NULL
              AND sim_date <= DATE '2026-07-31'
              AND forecast_month IN (DATE '2026-08-01', DATE '2026-09-01')
            QUALIFY row_number() OVER (
                PARTITION BY sku, forecast_month ORDER BY sim_date DESC, forecast_id DESC
            ) = 1
        ), exposure AS (
            SELECT s.sku,
                   sum(f.forecast_units * (s.list_price - s.unit_cost)) AS gross_profit_at_risk
            FROM latest_forecasts f
            JOIN catalog.skus s USING (sku)
            JOIN catalog.suppliers sup ON sup.supplier_id = s.primary_supplier_id
            WHERE sup.is_active AND sup.reliability_score < 0.90
            GROUP BY s.sku
        )
        SELECT sku || ':' || printf('%.2f', gross_profit_at_risk) AS answer
        FROM exposure
        ORDER BY gross_profit_at_risk DESC, sku
        LIMIT 1
        """,
    ),
    Task(
        "AC-004",
        "T01",
        "Product portfolio and unit economics",
        "hard",
        "Among SKUs scheduled to launch after 2026-07-31 but before year-end, which had the greatest remaining tooling net book value per unit in the latest forecast for its launch month? Break ties by SKU.",
        pair_guidelines(2, "sku"),
        pair_criteria(2),
        (
            "catalog.skus",
            "comms.forecasts",
            "ops.supplier_quote_commitments",
            "finance.capex",
        ),
        """
        WITH launch_forecast AS (
            SELECT s.sku, s.launch_date, f.forecast_units
            FROM catalog.skus s
            JOIN comms.forecasts f
              ON f.sku = s.sku
             AND f.forecast_month = date_trunc('month', s.launch_date)
            WHERE s.launch_date > DATE '2026-07-31'
              AND s.launch_date <= DATE '2026-12-31'
              AND s.is_active
              AND f.sim_date <= DATE '2026-07-31'
            QUALIFY row_number() OVER (
                PARTITION BY s.sku ORDER BY f.sim_date DESC, f.forecast_id DESC
            ) = 1
        ), capital_intensity AS (
            SELECT l.sku,
                   sum(c.net_book_value) / nullif(l.forecast_units, 0) AS dollars_per_unit
            FROM launch_forecast l
            JOIN ops.supplier_quote_commitments q
              ON q.materialized_sku = l.sku AND q.status = 'accepted'
            JOIN finance.capex c ON c.capex_id = q.capex_id
            GROUP BY l.sku, l.forecast_units
        )
        SELECT sku || ':' || printf('%.2f', dollars_per_unit) AS answer
        FROM capital_intensity
        ORDER BY dollars_per_unit DESC, sku
        LIMIT 1
        """,
    ),

    # 02 — DTC customers and realized revenue
    Task(
        "AC-005",
        "T02",
        "DTC customers and realized revenue",
        "easy",
        "Which acquisition channel produced the most DTC orders placed in June 2026 that ultimately shipped?",
        string_guidelines("channel name"),
        string_criteria(),
        ("dtc.orders",),
        """
        SELECT channel AS answer
        FROM dtc.orders
        WHERE status = 'shipped'
          AND sim_date BETWEEN DATE '2026-06-01' AND DATE '2026-06-30'
        GROUP BY channel
        ORDER BY count(*) DESC, channel
        LIMIT 1
        """,
    ),
    Task(
        "AC-006",
        "T02",
        "DTC customers and realized revenue",
        "hard",
        "For the 2026 Q1 customer cohort, which acquisition channel produced the highest average 90-day net merchandise revenue per acquired customer? Break ties alphabetically.",
        pair_guidelines(2, "channel"),
        pair_criteria(2),
        ("dtc.customers", "dtc.orders", "dtc.order_items", "dtc.returns", "finance.customer_credits"),
        """
        WITH cohort AS (
            SELECT customer_id, acquisition_channel, first_order_date
            FROM dtc.customers
            WHERE first_order_date BETWEEN DATE '2026-01-01' AND DATE '2026-03-31'
        ), eligible_items AS (
            SELECT c.customer_id, c.acquisition_channel, c.first_order_date,
                   i.order_item_id, i.line_total
            FROM cohort c
            JOIN dtc.orders o ON o.customer_id = c.customer_id
            JOIN dtc.order_items i USING (order_id)
            WHERE o.status = 'shipped'
              AND o.ship_date BETWEEN c.first_order_date AND c.first_order_date + INTERVAL 89 DAY
        ), refunds AS (
            SELECT e.customer_id, e.order_item_id,
                   sum(CASE WHEN cr.credit_type = 'reversal' THEN -(cr.amount - cr.tax_amount)
                            ELSE cr.amount - cr.tax_amount END) AS refunds
            FROM eligible_items e
            JOIN dtc.returns r USING (order_item_id)
            JOIN finance.customer_credits cr
              ON cr.source_type = 'return' AND cr.source_id = r.return_id
            WHERE cr.credit_date BETWEEN e.first_order_date AND e.first_order_date + INTERVAL 89 DAY
            GROUP BY e.customer_id, e.order_item_id
        ), customer_value AS (
            SELECT c.customer_id, c.acquisition_channel,
                   coalesce(sum(e.line_total - coalesce(r.refunds, 0)), 0) AS net_revenue
            FROM cohort c
            LEFT JOIN eligible_items e USING (customer_id, acquisition_channel, first_order_date)
            LEFT JOIN refunds r USING (customer_id, order_item_id)
            GROUP BY c.customer_id, c.acquisition_channel
        ), channel_value AS (
            SELECT acquisition_channel, avg(net_revenue) AS avg_value
            FROM customer_value
            GROUP BY acquisition_channel
        )
        SELECT acquisition_channel || ':' || printf('%.2f', avg_value) AS answer
        FROM channel_value
        ORDER BY avg_value DESC, acquisition_channel
        LIMIT 1
        """,
    ),
    Task(
        "AC-007",
        "T02",
        "DTC customers and realized revenue",
        "hard",
        "Among customers acquired in 2026 Q1 who placed at least two shipped orders by 2026-06-30, which product generated the most contribution after each customer's first shipped order, using refunds known by 2026-07-31? Break ties alphabetically by product name.",
        pair_guidelines(2, "product_name"),
        pair_criteria(2),
        (
            "dtc.customers",
            "dtc.orders",
            "dtc.order_items",
            "dtc.returns",
            "finance.customer_credits",
            "catalog.skus",
            "catalog.products",
        ),
        """
        WITH ranked_orders AS (
            SELECT o.order_id, o.customer_id,
                   row_number() OVER (
                       PARTITION BY o.customer_id ORDER BY o.ship_date, o.order_id
                   ) AS shipped_order_number,
                   count(*) OVER (PARTITION BY o.customer_id) AS shipped_order_count
            FROM dtc.orders o
            JOIN dtc.customers c USING (customer_id)
            WHERE c.first_order_date BETWEEN DATE '2026-01-01' AND DATE '2026-03-31'
              AND o.status = 'shipped'
              AND o.ship_date <= DATE '2026-06-30'
        ), return_events AS (
            SELECT r.return_id, r.order_item_id,
                   sum(CASE WHEN cr.credit_type = 'reversal' THEN -(cr.amount - cr.tax_amount)
                            ELSE cr.amount - cr.tax_amount END) AS refund_amount,
                   CASE WHEN r.was_restocked AND r.status = 'refunded'
                                  AND r.resolved_date <= DATE '2026-07-31'
                        THEN r.accepted_qty ELSE 0 END AS restocked_qty
            FROM dtc.returns r
            LEFT JOIN finance.customer_credits cr
              ON cr.source_type = 'return' AND cr.source_id = r.return_id
             AND cr.credit_date <= DATE '2026-07-31'
            GROUP BY r.return_id, r.order_item_id, r.was_restocked, r.status,
                     r.resolved_date, r.accepted_qty
        ), refunds AS (
            SELECT order_item_id, sum(refund_amount) AS refund_amount,
                   sum(restocked_qty) AS restocked_qty
            FROM return_events
            GROUP BY order_item_id
        ), contribution AS (
            SELECT p.name,
                   sum(i.line_total - i.qty * i.unit_cost - coalesce(r.refund_amount, 0)
                       + coalesce(r.restocked_qty, 0) * i.unit_cost) AS dollars
            FROM dtc.order_items i
            JOIN ranked_orders ro USING (order_id)
            JOIN catalog.skus s USING (sku)
            JOIN catalog.products p USING (product_id)
            LEFT JOIN refunds r USING (order_item_id)
            WHERE ro.shipped_order_count >= 2 AND ro.shipped_order_number > 1
            GROUP BY p.name
        )
        SELECT name || ':' || printf('%.2f', dollars) AS answer
        FROM contribution
        ORDER BY dollars DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-008",
        "T02",
        "DTC customers and realized revenue",
        "hard",
        "For customers acquired in 2026 Q1 who placed a second shipped order by 2026-07-31, which acquisition channel had the longest median interval between the first and second shipped orders? Break ties alphabetically.",
        pair_guidelines(2, "channel"),
        pair_criteria(2),
        ("dtc.customers", "dtc.orders"),
        """
        WITH ranked AS (
            SELECT c.customer_id, c.acquisition_channel, o.ship_date,
                   row_number() OVER (
                       PARTITION BY c.customer_id ORDER BY o.ship_date, o.order_id
                   ) AS order_number
            FROM dtc.customers c
            JOIN dtc.orders o USING (customer_id)
            WHERE c.first_order_date BETWEEN DATE '2026-01-01' AND DATE '2026-03-31'
              AND o.status = 'shipped' AND o.ship_date <= DATE '2026-07-31'
        ), intervals AS (
            SELECT customer_id, acquisition_channel,
                   date_diff(
                       'day',
                       min(ship_date) FILTER (WHERE order_number = 1),
                       min(ship_date) FILTER (WHERE order_number = 2)
                   ) AS days_to_second
            FROM ranked
            GROUP BY customer_id, acquisition_channel
            HAVING max(order_number) >= 2
        ), channel_medians AS (
            SELECT acquisition_channel, median(days_to_second) AS median_days
            FROM intervals
            GROUP BY acquisition_channel
        )
        SELECT acquisition_channel || ':' || printf('%.2f', median_days) AS answer
        FROM channel_medians
        ORDER BY median_days DESC, acquisition_channel
        LIMIT 1
        """,
    ),

    # 03 — Marketing efficiency and planning
    Task(
        "AC-009",
        "T03",
        "Marketing efficiency and planning",
        "easy",
        "Which paid marketing channel had the highest total ad spend during 2026 H1?",
        string_guidelines("channel name"),
        string_criteria(),
        ("marketing.ad_spend_daily",),
        """
        SELECT channel AS answer
        FROM marketing.ad_spend_daily
        WHERE sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
        GROUP BY channel
        ORDER BY sum(spend) DESC, channel
        LIMIT 1
        """,
    ),
    Task(
        "AC-010",
        "T03",
        "Marketing efficiency and planning",
        "hard",
        "Among affiliate, paid_search, and paid_social, which channel had the highest net merchandise revenue multiple on H1 acquisition spend by 2026-07-31? Break ties alphabetically.",
        pair_guidelines(4, "channel"),
        pair_criteria(4),
        (
            "marketing.ad_spend_daily",
            "dtc.customers",
            "dtc.orders",
            "dtc.order_items",
            "dtc.returns",
            "finance.customer_credits",
        ),
        """
        WITH spend AS (
            SELECT channel, sum(spend) AS dollars
            FROM marketing.ad_spend_daily
            WHERE sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND channel IN ('affiliate', 'paid_search', 'paid_social')
            GROUP BY channel
        ), item_refunds AS (
            SELECT r.order_item_id,
                   sum(CASE WHEN cr.credit_type = 'reversal' THEN -(cr.amount - cr.tax_amount)
                            ELSE cr.amount - cr.tax_amount END) AS refunds
            FROM dtc.returns r
            JOIN finance.customer_credits cr
              ON cr.source_type = 'return' AND cr.source_id = r.return_id
            WHERE cr.credit_date <= DATE '2026-07-31'
            GROUP BY r.order_item_id
        ), revenue AS (
            SELECT c.acquisition_channel AS channel,
                   sum(i.line_total - coalesce(r.refunds, 0)) AS dollars
            FROM dtc.customers c
            JOIN dtc.orders o ON o.customer_id = c.customer_id
            JOIN dtc.order_items i USING (order_id)
            LEFT JOIN item_refunds r USING (order_item_id)
            WHERE c.first_order_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND c.acquisition_channel IN ('affiliate', 'paid_search', 'paid_social')
              AND o.status = 'shipped' AND o.ship_date <= DATE '2026-07-31'
            GROUP BY c.acquisition_channel
        ), payback AS (
            SELECT s.channel, r.dollars / nullif(s.dollars, 0) AS ratio
            FROM spend s JOIN revenue r USING (channel)
        )
        SELECT channel || ':' || printf('%.4f', ratio) AS answer
        FROM payback
        ORDER BY ratio DESC, channel
        LIMIT 1
        """,
    ),
    Task(
        "AC-011",
        "T03",
        "Marketing efficiency and planning",
        "hard",
        "Which paid channel increased spend from 2026 Q1 to Q2 by the greatest percentage despite a decline in average 30-day net merchandise revenue from newly acquired customers? Break ties alphabetically.",
        pair_guidelines(2, "channel"),
        pair_criteria(2),
        (
            "marketing.ad_spend_daily",
            "dtc.customers",
            "dtc.orders",
            "dtc.order_items",
            "dtc.returns",
            "finance.customer_credits",
        ),
        """
        WITH quarterly_spend AS (
            SELECT channel,
                   sum(spend) FILTER (WHERE sim_date <= DATE '2026-03-31') AS q1_spend,
                   sum(spend) FILTER (WHERE sim_date >= DATE '2026-04-01') AS q2_spend
            FROM marketing.ad_spend_daily
            WHERE sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND channel IN ('affiliate', 'paid_search', 'paid_social')
            GROUP BY channel
        ), cohort AS (
            SELECT customer_id, acquisition_channel AS channel, first_order_date,
                   CASE WHEN first_order_date <= DATE '2026-03-31' THEN 'q1' ELSE 'q2' END AS quarter
            FROM dtc.customers
            WHERE first_order_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND acquisition_channel IN ('affiliate', 'paid_search', 'paid_social')
        ), eligible_items AS (
            SELECT c.customer_id, c.channel, c.quarter, c.first_order_date,
                   i.order_item_id, i.line_total
            FROM cohort c
            JOIN dtc.orders o USING (customer_id)
            JOIN dtc.order_items i USING (order_id)
            WHERE o.status = 'shipped'
              AND o.ship_date BETWEEN c.first_order_date AND c.first_order_date + INTERVAL 29 DAY
        ), refunds AS (
            SELECT e.order_item_id,
                   sum(CASE WHEN cr.credit_type = 'reversal' THEN -(cr.amount - cr.tax_amount)
                            ELSE cr.amount - cr.tax_amount END) AS refunds
            FROM eligible_items e
            JOIN dtc.returns r USING (order_item_id)
            JOIN finance.customer_credits cr
              ON cr.source_type = 'return' AND cr.source_id = r.return_id
            WHERE cr.credit_date BETWEEN e.first_order_date AND e.first_order_date + INTERVAL 29 DAY
            GROUP BY e.order_item_id
        ), customer_value AS (
            SELECT c.customer_id, c.channel, c.quarter,
                   coalesce(sum(e.line_total - coalesce(r.refunds, 0)), 0) AS net_revenue
            FROM cohort c
            LEFT JOIN eligible_items e USING (customer_id, channel, quarter, first_order_date)
            LEFT JOIN refunds r USING (order_item_id)
            GROUP BY c.customer_id, c.channel, c.quarter
        ), channel_value AS (
            SELECT channel,
                   avg(net_revenue) FILTER (WHERE quarter = 'q1') AS q1_value,
                   avg(net_revenue) FILTER (WHERE quarter = 'q2') AS q2_value
            FROM customer_value
            GROUP BY channel
        ), candidates AS (
            SELECT s.channel, 100.0 * (s.q2_spend - s.q1_spend) / nullif(s.q1_spend, 0) AS spend_growth
            FROM quarterly_spend s
            JOIN channel_value v USING (channel)
            WHERE s.q2_spend > s.q1_spend AND v.q2_value < v.q1_value
        )
        SELECT channel || ':' || printf('%.2f', spend_growth) AS answer
        FROM candidates
        ORDER BY spend_growth DESC, channel
        LIMIT 1
        """,
    ),
    Task(
        "AC-012",
        "T03",
        "Marketing efficiency and planning",
        "hard",
        "Which 2026 H1 marketing spend-planning review had the largest absolute error between modeled incremental revenue and the following week's realized attributed-revenue lift over the preceding week? Break ties by review_id.",
        pair_guidelines(2, "review_id"),
        pair_criteria(2),
        ("marketing.spend_planning_reviews", "marketing.ad_spend_daily"),
        """
        WITH realized AS (
            SELECT r.review_id, r.modeled_incremental_revenue,
                   sum(a.attributed_revenue) FILTER (
                       WHERE a.sim_date BETWEEN r.sim_date AND r.sim_date + INTERVAL 6 DAY
                   )
                   - sum(a.attributed_revenue) FILTER (
                       WHERE a.sim_date BETWEEN r.sim_date - INTERVAL 7 DAY
                                            AND r.sim_date - INTERVAL 1 DAY
                   ) AS realized_lift
            FROM marketing.spend_planning_reviews r
            JOIN marketing.ad_spend_daily a
              ON a.sim_date BETWEEN r.sim_date - INTERVAL 7 DAY
                                AND r.sim_date + INTERVAL 6 DAY
            WHERE r.sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND r.action = 'scale'
              AND r.disposition_supported
              AND abs(r.applied_weekly_spend - r.scale_candidate_weekly) <= 1
            GROUP BY r.review_id, r.modeled_incremental_revenue
        )
        SELECT review_id || ':' || printf('%.2f', abs(realized_lift - modeled_incremental_revenue)) AS answer
        FROM realized
        ORDER BY abs(realized_lift - modeled_incremental_revenue) DESC, review_id
        LIMIT 1
        """,
    ),

    # 04 — Wholesale account performance
    Task(
        "AC-013",
        "T04",
        "Wholesale account performance",
        "easy",
        "Which active retail account had the longest contractual payment terms on 2026-07-31? Break ties alphabetically by account name.",
        string_guidelines("account name"),
        string_criteria(),
        ("wholesale.retail_accounts",),
        """
        SELECT name AS answer
        FROM wholesale.retail_accounts
        WHERE status = 'active'
        ORDER BY payment_terms_days DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-014",
        "T04",
        "Wholesale account performance",
        "hard",
        "Which retail accounts breached the service commitment in force for wholesale orders placed during 2026 H1, and by how many basis points? Return account:shortfall pairs from largest to smallest shortfall, rounding each shortfall to two decimal places.",
        list_guidelines(2, "account_name", ordered=True),
        list_criteria(2, ordered=True),
        (
            "wholesale.retail_accounts",
            "wholesale.account_prospects",
            "wholesale.line_reviews",
            "wholesale.wholesale_orders",
        ),
        """
        WITH initial_terms AS (
            SELECT resulting_account_id AS account_id,
                   CAST(json_extract_string(
                       lifecycle_payload, '$.outcome.fill_rate_requirement'
                   ) AS DOUBLE) AS fill_rate_requirement
            FROM wholesale.account_prospects
            WHERE status = 'won' AND resulting_account_id IS NOT NULL
        ), order_terms AS (
            SELECT o.wholesale_order_id, o.account_id, o.qty_ordered, o.qty_shipped,
                   coalesce(lr.fill_rate_requirement, it.fill_rate_requirement) AS required_rate
            FROM wholesale.retail_accounts a
            JOIN wholesale.wholesale_orders o USING (account_id)
            LEFT JOIN initial_terms it USING (account_id)
            LEFT JOIN wholesale.line_reviews lr
              ON lr.account_id = o.account_id
             AND lr.application_outcome = 'applied'
             AND o.order_date BETWEEN lr.contract_start_date AND lr.contract_end_date
            WHERE o.order_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND coalesce(lr.fill_rate_requirement, it.fill_rate_requirement) IS NOT NULL
            QUALIFY row_number() OVER (
                PARTITION BY o.wholesale_order_id ORDER BY lr.sim_date DESC NULLS LAST
            ) = 1
        ), account_service AS (
            SELECT a.name,
                   sum(t.qty_shipped)::DOUBLE / nullif(sum(t.qty_ordered), 0) AS realized_rate,
                   sum(t.qty_ordered * t.required_rate) / nullif(sum(t.qty_ordered), 0) AS required_rate
            FROM order_terms t
            JOIN wholesale.retail_accounts a USING (account_id)
            GROUP BY a.name
        ), breaches AS (
            SELECT name, (required_rate - realized_rate) * 10000 AS shortfall_bps
            FROM account_service
            WHERE realized_rate < required_rate
        )
        SELECT string_agg(
                   name || ':' || printf('%.2f', shortfall_bps),
                   ', ' ORDER BY shortfall_bps DESC, name
               ) AS answer
        FROM breaches
        """,
    ),
    Task(
        "AC-015",
        "T04",
        "Wholesale account performance",
        "hard",
        "Which retail account suffered the highest net chargeback loss as a percentage of 2026 H1 shipped revenue, using losses posted through 2026-07-31? Break ties alphabetically.",
        pair_guidelines(4, "account_name"),
        pair_criteria(4),
        (
            "wholesale.retail_accounts",
            "wholesale.chargebacks",
            "wholesale.wholesale_shipments",
            "wholesale.wholesale_order_items",
            "finance.customer_credits",
        ),
        """
        WITH revenue AS (
            SELECT ws.account_id, sum(ws.qty_shipped * wi.unit_price) AS shipped_revenue
            FROM wholesale.wholesale_shipments ws
            JOIN wholesale.wholesale_order_items wi USING (wholesale_order_item_id)
            WHERE ws.ship_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY ws.account_id
        ), eligible_chargebacks AS (
            SELECT DISTINCT cb.chargeback_id, cb.account_id
            FROM wholesale.chargebacks cb
            JOIN wholesale.wholesale_shipments ws
              ON ws.wholesale_order_id = cb.wholesale_order_id
             AND ws.ship_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
        ), losses AS (
            SELECT e.account_id,
                   sum(CASE WHEN c.credit_type = 'reversal' THEN -c.amount ELSE c.amount END) AS loss
            FROM eligible_chargebacks e
            JOIN finance.customer_credits c
              ON c.source_type = 'chargeback'
             AND c.source_id = e.chargeback_id
             AND c.status = 'posted'
             AND c.credit_date <= DATE '2026-07-31'
            GROUP BY e.account_id
        ), rates AS (
            SELECT a.name, 100.0 * coalesce(l.loss, 0) / nullif(r.shipped_revenue, 0) AS loss_rate
            FROM revenue r
            JOIN wholesale.retail_accounts a USING (account_id)
            LEFT JOIN losses l USING (account_id)
        )
        SELECT name || ':' || printf('%.4f', loss_rate) AS answer
        FROM rates
        ORDER BY loss_rate DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-016",
        "T04",
        "Wholesale account performance",
        "hard",
        "Among line reviews applied on 2026-01-01, which account experienced the largest deterioration in wholesale order fill rate from the preceding 60 days to the following 60 days? Break ties alphabetically.",
        pair_guidelines(2, "account_name"),
        pair_criteria(2),
        (
            "wholesale.retail_accounts",
            "wholesale.line_reviews",
            "wholesale.wholesale_orders",
        ),
        """
        WITH reviews AS (
            SELECT line_review_id, sim_date, account_id
            FROM wholesale.line_reviews
            WHERE sim_date = DATE '2026-01-01' AND application_outcome = 'applied'
        ), rates AS (
            SELECT r.line_review_id, r.account_id,
                   sum(o.qty_shipped) FILTER (
                       WHERE o.order_date BETWEEN r.sim_date - INTERVAL 60 DAY
                                              AND r.sim_date - INTERVAL 1 DAY
                   )::DOUBLE
                   / nullif(sum(o.qty_ordered) FILTER (
                       WHERE o.order_date BETWEEN r.sim_date - INTERVAL 60 DAY
                                              AND r.sim_date - INTERVAL 1 DAY
                   ), 0) AS before_rate,
                   sum(o.qty_shipped) FILTER (
                       WHERE o.order_date BETWEEN r.sim_date
                                              AND r.sim_date + INTERVAL 59 DAY
                   )::DOUBLE
                   / nullif(sum(o.qty_ordered) FILTER (
                       WHERE o.order_date BETWEEN r.sim_date
                                              AND r.sim_date + INTERVAL 59 DAY
                   ), 0) AS after_rate
            FROM reviews r
            JOIN wholesale.wholesale_orders o USING (account_id)
            GROUP BY r.line_review_id, r.account_id
        ), changes AS (
            SELECT a.name, (before_rate - after_rate) * 100 AS deterioration_points
            FROM rates r JOIN wholesale.retail_accounts a USING (account_id)
            WHERE before_rate > after_rate
        )
        SELECT name || ':' || printf('%.2f', deterioration_points) AS answer
        FROM changes
        ORDER BY deterioration_points DESC, name
        LIMIT 1
        """,
    ),

    # 05 — Inventory availability and demand cover
    Task(
        "AC-017",
        "T05",
        "Inventory availability and demand cover",
        "easy",
        "How many SKUs were marked stocked out in the inventory snapshot on 2026-07-31?",
        integer_guidelines(),
        number_criteria(0),
        ("ops.inventory_snapshots",),
        """
        SELECT CAST(count(*) AS VARCHAR) AS answer
        FROM ops.inventory_snapshots
        WHERE sim_date = DATE '2026-07-31' AND is_stocked_out
        """,
    ),
    Task(
        "AC-018",
        "T05",
        "Inventory availability and demand cover",
        "hard",
        "Which SKU had the greatest estimated contribution opportunity lost to stockout days during 2026 H1? Break ties by SKU.",
        pair_guidelines(2, "sku"),
        pair_criteria(2),
        (
            "ops.inventory_snapshots",
            "dtc.orders",
            "dtc.order_items",
            "wholesale.wholesale_shipments",
            "wholesale.wholesale_order_items",
            "catalog.skus",
        ),
        """
        WITH daily_contribution AS (
            SELECT sim_date, sku, sum(contribution) AS contribution
            FROM (
                SELECT o.ship_date AS sim_date, i.sku,
                       sum(i.line_total - i.qty * i.unit_cost) AS contribution
                FROM dtc.orders o
                JOIN dtc.order_items i USING (order_id)
                WHERE o.status = 'shipped'
                  AND o.ship_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
                GROUP BY o.ship_date, i.sku
                UNION ALL
                SELECT ws.ship_date AS sim_date, ws.sku,
                       sum(ws.qty_shipped * (wi.unit_price - s.unit_cost)) AS contribution
                FROM wholesale.wholesale_shipments ws
                JOIN wholesale.wholesale_order_items wi USING (wholesale_order_item_id)
                JOIN catalog.skus s ON s.sku = ws.sku
                WHERE ws.ship_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
                GROUP BY ws.ship_date, ws.sku
            ) x
            GROUP BY sim_date, sku
        ), sku_loss AS (
            SELECT i.sku,
                   avg(coalesce(d.contribution, 0)) FILTER (WHERE NOT i.is_stocked_out)
                   * count(*) FILTER (WHERE i.is_stocked_out) AS estimated_loss
            FROM ops.inventory_snapshots i
            LEFT JOIN daily_contribution d USING (sim_date, sku)
            WHERE i.sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY i.sku
        )
        SELECT sku || ':' || printf('%.2f', estimated_loss) AS answer
        FROM sku_loss
        ORDER BY estimated_loss DESC, sku
        LIMIT 1
        """,
    ),
    Task(
        "AC-019",
        "T05",
        "Inventory availability and demand cover",
        "hard",
        "On 2026-07-31, which active launched SKU had the highest total committed inventory capital per unit shipped across both channels during the preceding 90 days? Break ties by SKU.",
        pair_guidelines(2, "sku"),
        pair_criteria(2),
        (
            "ops.inventory_snapshots",
            "catalog.skus",
            "dtc.orders",
            "dtc.order_items",
            "wholesale.wholesale_shipments",
        ),
        """
        WITH shipped AS (
            SELECT sku, sum(units) AS units
            FROM (
                SELECT i.sku, sum(i.qty) AS units
                FROM dtc.orders o JOIN dtc.order_items i USING (order_id)
                WHERE o.status = 'shipped'
                  AND o.ship_date BETWEEN DATE '2026-05-03' AND DATE '2026-07-31'
                GROUP BY i.sku
                UNION ALL
                SELECT sku, sum(qty_shipped) AS units
                FROM wholesale.wholesale_shipments
                WHERE ship_date BETWEEN DATE '2026-05-03' AND DATE '2026-07-31'
                GROUP BY sku
            ) x GROUP BY sku
        ), productivity AS (
            SELECT i.sku,
                   (i.inventory_value + i.on_order_units * i.unit_cost) / nullif(s.units, 0) AS capital_per_unit
            FROM ops.inventory_snapshots i
            JOIN catalog.skus c USING (sku)
            JOIN shipped s USING (sku)
            WHERE i.sim_date = DATE '2026-07-31'
              AND c.is_active AND c.launch_date <= DATE '2026-07-31'
              AND (c.discontinued_date IS NULL OR c.discontinued_date > DATE '2026-07-31')
        )
        SELECT sku || ':' || printf('%.2f', capital_per_unit) AS answer
        FROM productivity
        ORDER BY capital_per_unit DESC, sku
        LIMIT 1
        """,
    ),
    Task(
        "AC-020",
        "T05",
        "Inventory availability and demand cover",
        "hard",
        "Using the inventory position on 2026-07-31, inbound purchase orders expected by 2026-08-31, and the trailing 28-day omnichannel run rate, which active launched SKU had the lowest projected ending units on 2026-08-31? Break ties by SKU.",
        pair_guidelines(2, "sku"),
        pair_criteria(2),
        (
            "catalog.skus",
            "ops.inventory_snapshots",
            "ops.purchase_orders",
            "ops.inbound_containers",
            "ops.po_receipts",
            "dtc.orders",
            "dtc.order_items",
            "wholesale.wholesale_shipments",
        ),
        """
        WITH demand AS (
            SELECT sku, sum(units) AS units
            FROM (
                SELECT i.sku, sum(i.qty) AS units
                FROM dtc.order_items i JOIN dtc.orders o USING (order_id)
                WHERE o.status = 'shipped'
                  AND o.ship_date BETWEEN DATE '2026-07-04' AND DATE '2026-07-31'
                GROUP BY i.sku
                UNION ALL
                SELECT sku, sum(qty_shipped) AS units
                FROM wholesale.wholesale_shipments
                WHERE ship_date BETWEEN DATE '2026-07-04' AND DATE '2026-07-31'
                GROUP BY sku
            ) x GROUP BY sku
        ), receipts AS (
            SELECT po_id, sum(qty_received + qty_damaged) AS processed_units
            FROM ops.po_receipts
            WHERE received_date <= DATE '2026-07-31'
            GROUP BY po_id
        ), containers AS (
            SELECT po_id, sum(shipped_qty) AS shipped_units
            FROM ops.inbound_containers
            GROUP BY po_id
        ), inbound AS (
            SELECT p.sku,
                   sum(greatest(
                       CASE WHEN p.status = 'in_transit'
                            THEN coalesce(c.shipped_units, p.qty)
                            ELSE p.qty END - coalesce(r.processed_units, 0),
                       0
                   )) AS units
            FROM ops.purchase_orders p
            LEFT JOIN receipts r USING (po_id)
            LEFT JOIN containers c USING (po_id)
            WHERE p.status IN ('in_production', 'in_transit')
              AND p.expected_arrival_date BETWEEN DATE '2026-08-01' AND DATE '2026-08-31'
            GROUP BY p.sku
        ), projection AS (
            SELECT i.sku,
                   i.available_units + coalesce(b.units, 0)
                   - coalesce(d.units, 0) / 28.0 * 31 AS ending_units
            FROM ops.inventory_snapshots i
            JOIN catalog.skus s USING (sku)
            LEFT JOIN demand d USING (sku)
            LEFT JOIN inbound b USING (sku)
            WHERE i.sim_date = DATE '2026-07-31'
              AND s.is_active AND s.launch_date <= DATE '2026-07-31'
              AND (s.discontinued_date IS NULL OR s.discontinued_date > DATE '2026-07-31')
        )
        SELECT sku || ':' || printf('%.2f', ending_units) AS answer
        FROM projection
        ORDER BY ending_units, sku
        LIMIT 1
        """,
    ),

    # 06 — Procurement and supplier risk
    Task(
        "AC-021",
        "T06",
        "Procurement and supplier risk",
        "easy",
        "Which active supplier had the highest reliability_score on 2026-07-31? Break ties alphabetically by supplier name.",
        string_guidelines("supplier name"),
        string_criteria(),
        ("catalog.suppliers",),
        """
        SELECT name AS answer
        FROM catalog.suppliers
        WHERE is_active
        ORDER BY reliability_score DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-022",
        "T06",
        "Procurement and supplier risk",
        "hard",
        "Which supplier was associated with the most inbound landed-quality leakage during 2026 H1 when accrued demurrage and the purchase cost of damaged receipt units are considered together? Break ties alphabetically.",
        pair_guidelines(2, "supplier_name"),
        pair_criteria(2),
        (
            "ops.inbound_containers",
            "ops.po_receipts",
            "ops.purchase_orders",
            "finance.ap_bills",
            "catalog.suppliers",
        ),
        """
        WITH demurrage AS (
            SELECT coalesce(b.supplier_id, c.supplier_id) AS supplier_id,
                   sum(b.amount) AS dollars
            FROM finance.ap_bills b
            JOIN ops.inbound_containers c
              ON b.ref_type = 'container' AND b.ref_id = c.container_id
            WHERE b.vendor_type = 'demurrage'
              AND b.bill_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY coalesce(b.supplier_id, c.supplier_id)
        ), damage AS (
            SELECT p.supplier_id, sum(r.qty_damaged * p.unit_cost) AS dollars
            FROM ops.po_receipts r
            JOIN ops.purchase_orders p USING (po_id)
            WHERE r.received_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY p.supplier_id
        ), leakage AS (
            SELECT s.name, coalesce(dem.dollars, 0) + coalesce(dam.dollars, 0) AS dollars
            FROM catalog.suppliers s
            LEFT JOIN demurrage dem USING (supplier_id)
            LEFT JOIN damage dam USING (supplier_id)
            WHERE coalesce(dem.dollars, 0) + coalesce(dam.dollars, 0) > 0
        )
        SELECT name || ':' || printf('%.2f', dollars) AS answer
        FROM leakage
        ORDER BY dollars DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-023",
        "T06",
        "Procurement and supplier risk",
        "hard",
        "As of 2026-07-31, which supplier represented the largest cash requirement due by 2026-08-30 after avoiding double-counting purchase-order obligations already represented by AP bills? Break ties alphabetically.",
        pair_guidelines(2, "supplier_name"),
        pair_criteria(2),
        ("finance.ap_bills", "ops.purchase_orders", "catalog.sku_supplier_terms", "catalog.suppliers"),
        """
        WITH ap_due AS (
            SELECT supplier_id, sum(amount - amount_paid) AS dollars
            FROM finance.ap_bills
            WHERE supplier_id IS NOT NULL
              AND status <> 'paid'
              AND due_date <= DATE '2026-08-30'
            GROUP BY supplier_id
        ), effective_terms AS (
            SELECT sku, supplier_id, payment_terms_days
            FROM catalog.sku_supplier_terms
            WHERE status = 'active' AND effective_date <= DATE '2026-07-31'
            QUALIFY row_number() OVER (
                PARTITION BY sku, supplier_id ORDER BY effective_date DESC, quote_id DESC
            ) = 1
        ), unbilled_po_due AS (
            SELECT p.supplier_id,
                   sum(CASE WHEN p.deposit_paid_date IS NULL THEN p.deposit_amount ELSE 0 END)
                   + sum(CASE WHEN p.balance_paid_date IS NULL
                                   AND p.expected_ship_date
                                       + coalesce(t.payment_terms_days, 30) * INTERVAL 1 DAY
                                       <= DATE '2026-08-30'
                                   AND NOT EXISTS (
                                       SELECT 1 FROM finance.ap_bills b
                                       WHERE b.vendor_type = 'supplier'
                                         AND b.ref_type = 'purchase_order'
                                         AND b.ref_id = p.po_id
                                   )
                              THEN p.balance_amount ELSE 0 END) AS dollars
            FROM ops.purchase_orders p
            LEFT JOIN effective_terms t USING (sku, supplier_id)
            WHERE p.status IN ('in_production', 'in_transit')
            GROUP BY p.supplier_id
        ), exposure AS (
            SELECT s.name, coalesce(a.dollars, 0) + coalesce(p.dollars, 0) AS dollars
            FROM catalog.suppliers s
            LEFT JOIN ap_due a USING (supplier_id)
            LEFT JOIN unbilled_po_due p USING (supplier_id)
            WHERE coalesce(a.dollars, 0) + coalesce(p.dollars, 0) > 0
        )
        SELECT name || ':' || printf('%.2f', dollars) AS answer
        FROM exposure
        ORDER BY dollars DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-024",
        "T06",
        "Procurement and supplier risk",
        "hard",
        "For purchase orders delayed by a supplier during 2026 H1, which delay window would consume the largest percentage of the SKU's available inventory on the original arrival date if trailing 28-day omnichannel shipped demand continued? Break ties by purchase-order ID.",
        pair_guidelines(2, "purchase_order_id"),
        pair_criteria(2),
        (
            "workflow.events",
            "ops.purchase_orders",
            "ops.inventory_snapshots",
            "dtc.orders",
            "dtc.order_items",
            "wholesale.wholesale_shipments",
        ),
        """
        WITH delayed AS (
            SELECT e.document_id AS po_id, p.sku,
                   CAST(json_extract_string(e.detail, '$.prior_arrival_date') AS DATE) AS prior_arrival,
                   CAST(json_extract_string(e.detail, '$.new_arrival_date') AS DATE) AS revised_arrival
            FROM workflow.events e
            JOIN ops.purchase_orders p ON p.po_id = e.document_id
            WHERE e.event_type = 'supplier_schedule_changed'
              AND e.workflow = 'procure_to_pay'
              AND e.document_type = 'purchase_order'
              AND e.outcome = 'accepted'
              AND e.reason_code = 'supplier_delay'
              AND e.sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND CAST(json_extract_string(e.detail, '$.new_arrival_date') AS DATE)
                  > CAST(json_extract_string(e.detail, '$.prior_arrival_date') AS DATE)
        ), exposure AS (
            SELECT d.po_id, d.prior_arrival, d.revised_arrival, d.sku,
                   i.available_units,
                   (
                       SELECT coalesce(sum(oi.qty), 0)
                       FROM dtc.orders o
                       JOIN dtc.order_items oi USING (order_id)
                       WHERE o.status = 'shipped'
                         AND oi.sku = d.sku
                         AND o.ship_date BETWEEN d.prior_arrival - INTERVAL 28 DAY
                                             AND d.prior_arrival - INTERVAL 1 DAY
                   ) + (
                       SELECT coalesce(sum(ws.qty_shipped), 0)
                       FROM wholesale.wholesale_shipments ws
                       WHERE ws.sku = d.sku
                         AND ws.ship_date BETWEEN d.prior_arrival - INTERVAL 28 DAY
                                              AND d.prior_arrival - INTERVAL 1 DAY
                   ) AS trailing_units
            FROM delayed d
            JOIN ops.inventory_snapshots i
              ON i.sku = d.sku AND i.sim_date = d.prior_arrival
        ), risk AS (
            SELECT po_id,
                   100.0 * (trailing_units / 28.0)
                   * date_diff('day', prior_arrival, revised_arrival)
                   / nullif(available_units, 0) AS buffer_consumed_pct
            FROM exposure
        )
        SELECT po_id || ':' || printf('%.2f', buffer_consumed_pct) AS answer
        FROM risk
        ORDER BY buffer_consumed_pct DESC, po_id
        LIMIT 1
        """,
    ),

    # 07 — Customer experience and product quality
    Task(
        "AC-025",
        "T07",
        "Customer experience and product quality",
        "easy",
        "What was the most common support-ticket category opened during 2026 Q2? Break ties alphabetically.",
        string_guidelines("category"),
        string_criteria(),
        ("cx.support_tickets",),
        """
        SELECT category AS answer
        FROM cx.support_tickets
        WHERE opened_date BETWEEN DATE '2026-04-01' AND DATE '2026-06-30'
        GROUP BY category
        ORDER BY count(*) DESC, category
        LIMIT 1
        """,
    ),
    Task(
        "AC-026",
        "T07",
        "Customer experience and product quality",
        "hard",
        "Which product generated the largest observable customer-quality cash cost during 2026 H1 when return refunds and defect-or-damage support refunds are combined without over-allocating multi-product tickets? Break ties alphabetically.",
        pair_guidelines(2, "product_name"),
        pair_criteria(2),
        (
            "dtc.returns",
            "finance.customer_credits",
            "dtc.order_items",
            "cx.support_tickets",
            "catalog.skus",
            "catalog.products",
        ),
        """
        WITH credit_events AS (
            SELECT source_type, source_id, order_id,
                   CASE WHEN credit_type = 'reversal' THEN -amount ELSE amount END AS dollars
            FROM finance.customer_credits
            WHERE credit_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND source_type IN ('return', 'support_ticket')
        ), return_cost AS (
            SELECT p.product_id, p.name, sum(c.dollars) AS dollars
            FROM credit_events c
            JOIN dtc.returns r ON c.source_type = 'return' AND c.source_id = r.return_id
            JOIN dtc.order_items i USING (order_item_id)
            JOIN catalog.skus s ON s.sku = i.sku
            JOIN catalog.products p USING (product_id)
            GROUP BY p.product_id, p.name
        ), order_products AS (
            SELECT DISTINCT i.order_id, p.product_id, p.name
            FROM dtc.order_items i
            JOIN catalog.skus s USING (sku)
            JOIN catalog.products p USING (product_id)
        ), product_counts AS (
            SELECT order_id, count(*) AS product_count
            FROM order_products
            GROUP BY order_id
        ), support_cost AS (
            SELECT op.product_id, op.name,
                   sum(c.dollars / nullif(pc.product_count, 0)) AS dollars
            FROM credit_events c
            JOIN cx.support_tickets t
              ON c.source_type = 'support_ticket' AND c.source_id = t.ticket_id
            JOIN order_products op ON op.order_id = t.order_id
            JOIN product_counts pc ON pc.order_id = t.order_id
            WHERE t.category IN ('defect', 'damage')
            GROUP BY op.product_id, op.name
        ), total_cost AS (
            SELECT coalesce(r.name, s.name) AS name,
                   coalesce(r.dollars, 0) + coalesce(s.dollars, 0) AS dollars
            FROM return_cost r
            FULL OUTER JOIN support_cost s USING (product_id, name)
        )
        SELECT name || ':' || printf('%.2f', dollars) AS answer
        FROM total_cost
        ORDER BY dollars DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-027",
        "T07",
        "Customer experience and product quality",
        "hard",
        "For customers whose first 2026 H1 defect-or-damage ticket concerned a single-product order, which product generated the most follow-on support resolution hours from additional tickets opened for those customers during calendar days 1 through 30 after the triggering ticket date, starting on the next calendar day? Exclude the triggering ticket, count each customer once, and break ties alphabetically.",
        pair_guidelines(2, "product_name"),
        pair_criteria(2),
        ("cx.support_tickets", "dtc.order_items", "catalog.skus", "catalog.products"),
        """
        WITH order_products AS (
            SELECT i.order_id, min(p.product_id) AS product_id, min(p.name) AS product_name
            FROM dtc.order_items i
            JOIN catalog.skus s USING (sku)
            JOIN catalog.products p USING (product_id)
            GROUP BY i.order_id
            HAVING count(DISTINCT p.product_id) = 1
        ), ranked_incidents AS (
            SELECT t.customer_id, t.ticket_id, t.order_id, t.opened_date,
                   row_number() OVER (
                       PARTITION BY t.customer_id ORDER BY t.opened_date, t.ticket_id
                   ) AS occurrence
            FROM cx.support_tickets t
            WHERE t.opened_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND t.category IN ('defect', 'damage')
        ), qualifying AS (
            SELECT r.customer_id, r.ticket_id, r.opened_date,
                   op.product_id, op.product_name
            FROM ranked_incidents r
            JOIN order_products op USING (order_id)
            WHERE r.occurrence = 1
        ), follow_on AS (
            SELECT q.product_name, sum(f.resolution_hours) AS resolution_hours
            FROM qualifying q
            JOIN cx.support_tickets f
              ON f.customer_id = q.customer_id
             AND f.opened_date BETWEEN q.opened_date + INTERVAL 1 DAY
                                   AND q.opened_date + INTERVAL 30 DAY
            GROUP BY q.product_name
        )
        SELECT product_name || ':' || printf('%.2f', resolution_hours) AS answer
        FROM follow_on
        ORDER BY resolution_hours DESC, product_name
        LIMIT 1
        """,
    ),
    Task(
        "AC-028",
        "T07",
        "Customer experience and product quality",
        "hard",
        "Among acquisition channels whose customers recorded a first return during 2026 H1, which had the lowest percentage recovery in shipped recognized revenue during the 30 days after that return versus the preceding 30 days? Break ties alphabetically.",
        pair_guidelines(4, "channel"),
        pair_criteria(4),
        ("dtc.customers", "dtc.orders", "dtc.returns"),
        """
        WITH lifetime_first_returns AS (
            SELECT o.customer_id, min(r.requested_date) AS return_date
            FROM dtc.returns r
            JOIN dtc.orders o USING (order_id)
            GROUP BY o.customer_id
        ), first_returns AS (
            SELECT * FROM lifetime_first_returns
            WHERE return_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
        ), customer_windows AS (
            SELECT f.customer_id, f.return_date, c.acquisition_channel,
                   sum(o.subtotal + o.shipping_revenue) FILTER (
                       WHERE o.ship_date BETWEEN f.return_date - INTERVAL 30 DAY
                                             AND f.return_date - INTERVAL 1 DAY
                   ) AS before_revenue,
                   sum(o.subtotal + o.shipping_revenue) FILTER (
                       WHERE o.ship_date BETWEEN f.return_date + INTERVAL 1 DAY
                                             AND f.return_date + INTERVAL 30 DAY
                   ) AS after_revenue
            FROM first_returns f
            JOIN dtc.customers c USING (customer_id)
            LEFT JOIN dtc.orders o
              ON o.customer_id = f.customer_id AND o.status = 'shipped'
            GROUP BY f.customer_id, f.return_date, c.acquisition_channel
        ), recovery AS (
            SELECT acquisition_channel,
                   100.0 * sum(coalesce(after_revenue, 0)) / nullif(sum(before_revenue), 0) AS recovery_rate
            FROM customer_windows
            GROUP BY acquisition_channel
        )
        SELECT acquisition_channel || ':' || printf('%.4f', recovery_rate) AS answer
        FROM recovery
        ORDER BY recovery_rate, acquisition_channel
        LIMIT 1
        """,
    ),

    # 08 — Financial health and cash conversion
    Task(
        "AC-029",
        "T08",
        "Financial health and cash conversion",
        "easy",
        "What was closing cash on 2026-07-31?",
        number_guidelines(2),
        number_criteria(2),
        ("finance.cash_daily",),
        """
        SELECT printf('%.2f', closing_cash) AS answer
        FROM finance.cash_daily
        WHERE sim_date = DATE '2026-07-31'
        """,
    ),
    Task(
        "AC-030",
        "T08",
        "Financial health and cash conversion",
        "hard",
        "Which month in 2026 H1 had the largest EBITDA-to-cash divergence, and which non-operating or working-capital cash-flow line had the largest absolute movement in that month?",
        triple_guidelines(2, "YYYY-MM", "cash_flow_line"),
        triple_criteria(2),
        ("finance.cash_daily", "finance.pnl_daily"),
        """
        WITH monthly_gap AS (
            SELECT date_trunc('month', p.sim_date) AS month_start,
                   abs(sum(p.ebitda) - sum(c.net_change)) AS divergence
            FROM finance.pnl_daily p
            JOIN finance.cash_daily c USING (sim_date)
            WHERE p.sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY month_start
        ), selected_month AS (
            SELECT month_start
            FROM monthly_gap
            ORDER BY divergence DESC, month_start
            LIMIT 1
        ), components AS (
            SELECT s.month_start, component, amount
            FROM selected_month s
            JOIN LATERAL (
                SELECT * FROM (
                    SELECT 'cash_in_wholesale_ar' AS component, sum(cash_in_wholesale_ar) AS amount
                    FROM finance.cash_daily
                    WHERE date_trunc('month', sim_date) = s.month_start
                    UNION ALL
                    SELECT 'cash_in_inventory_liquidation', sum(cash_in_inventory_liquidation)
                    FROM finance.cash_daily
                    WHERE date_trunc('month', sim_date) = s.month_start
                    UNION ALL
                    SELECT 'cash_out_ap', sum(cash_out_ap)
                    FROM finance.cash_daily
                    WHERE date_trunc('month', sim_date) = s.month_start
                    UNION ALL
                    SELECT 'cash_out_deposits', sum(cash_out_deposits)
                    FROM finance.cash_daily
                    WHERE date_trunc('month', sim_date) = s.month_start
                    UNION ALL
                    SELECT 'cash_in_financing', sum(cash_in_financing)
                    FROM finance.cash_daily
                    WHERE date_trunc('month', sim_date) = s.month_start
                    UNION ALL
                    SELECT 'cash_out_debt_service', sum(cash_out_debt_service)
                    FROM finance.cash_daily
                    WHERE date_trunc('month', sim_date) = s.month_start
                    UNION ALL
                    SELECT 'cash_out_capex', sum(cash_out_capex)
                    FROM finance.cash_daily
                    WHERE date_trunc('month', sim_date) = s.month_start
                ) x
            ) x ON true
        )
        SELECT strftime(month_start, '%Y-%m') || ':' || component || ':' || printf('%.2f', amount) AS answer
        FROM components
        ORDER BY abs(amount) DESC, component
        LIMIT 1
        """,
    ),
    Task(
        "AC-031",
        "T08",
        "Financial health and cash conversion",
        "hard",
        "For wholesale invoices issued during 2026 H1, which retail account carried the greatest overdue receivable dollar-days as of 2026-07-31? Break ties alphabetically.",
        pair_guidelines(2, "account_name"),
        pair_criteria(2),
        ("finance.ar_invoices", "wholesale.retail_accounts"),
        """
        WITH risk AS (
            SELECT a.name,
                   sum(
                       greatest(i.amount - i.amount_paid - i.amount_credited, 0)
                       * greatest(date_diff('day', i.due_date, DATE '2026-07-31'), 0)
                   ) AS dollar_days
            FROM finance.ar_invoices i
            JOIN wholesale.retail_accounts a USING (account_id)
            WHERE i.invoice_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY a.name
        )
        SELECT name || ':' || printf('%.2f', dollar_days) AS answer
        FROM risk
        ORDER BY dollar_days DESC, name
        LIMIT 1
        """,
    ),
    Task(
        "AC-032",
        "T08",
        "Financial health and cash conversion",
        "hard",
        "On 2026-07-31, how many times could available liquidity cover all unpaid AP due by 2026-08-30 plus unbilled cash obligations on open purchase orders whose payments were due by that date?",
        number_guidelines(4),
        number_criteria(4),
        ("finance.cash_daily", "finance.ap_bills", "ops.purchase_orders", "catalog.sku_supplier_terms"),
        """
        WITH ap_due AS (
            SELECT coalesce(sum(amount - amount_paid), 0) AS dollars
            FROM finance.ap_bills
            WHERE status <> 'paid' AND due_date <= DATE '2026-08-30'
        ), effective_terms AS (
            SELECT sku, supplier_id, payment_terms_days
            FROM catalog.sku_supplier_terms
            WHERE status = 'active' AND effective_date <= DATE '2026-07-31'
            QUALIFY row_number() OVER (
                PARTITION BY sku, supplier_id ORDER BY effective_date DESC, quote_id DESC
            ) = 1
        ), unbilled_po_due AS (
            SELECT coalesce(sum(
                       CASE WHEN p.deposit_paid_date IS NULL THEN p.deposit_amount ELSE 0 END
                       + CASE WHEN p.balance_paid_date IS NULL
                                   AND p.expected_ship_date
                                       + coalesce(t.payment_terms_days, 30) * INTERVAL 1 DAY
                                       <= DATE '2026-08-30'
                                   AND NOT EXISTS (
                                       SELECT 1 FROM finance.ap_bills b
                                       WHERE b.vendor_type = 'supplier'
                                         AND b.ref_type = 'purchase_order'
                                         AND b.ref_id = p.po_id
                                   )
                              THEN p.balance_amount ELSE 0 END
                   ), 0) AS dollars
            FROM ops.purchase_orders p
            LEFT JOIN effective_terms t USING (sku, supplier_id)
            WHERE p.status IN ('in_production', 'in_transit')
        )
        SELECT printf('%.4f', c.available_liquidity / nullif(a.dollars + p.dollars, 0)) AS answer
        FROM finance.cash_daily c CROSS JOIN ap_due a CROSS JOIN unbilled_po_due p
        WHERE c.sim_date = DATE '2026-07-31'
        """,
    ),

    # 09 — Workforce and operating capacity
    Task(
        "AC-033",
        "T09",
        "Workforce and operating capacity",
        "easy",
        "What was the published total-company headcount KPI on 2026-07-31?",
        integer_guidelines(),
        number_criteria(0),
        ("finance.kpi_daily",),
        """
        SELECT CAST(headcount_total AS VARCHAR) AS answer
        FROM finance.kpi_daily
        WHERE sim_date = DATE '2026-07-31'
        """,
    ),
    Task(
        "AC-034",
        "T09",
        "Workforce and operating capacity",
        "hard",
        "For filled requisitions whose employee started during 2026 H1, which hire was followed by the largest improvement in its department's average utilization, in percentage points: the 30 calendar days before the start versus the 30 calendar days beginning on the start date? Break ties by requisition ID.",
        pair_guidelines(2, "requisition_id"),
        pair_criteria(2),
        ("hr.requisitions", "hr.department_load_daily"),
        """
        WITH windowed AS (
            SELECT r.req_id,
                   avg(l.utilization_pct) FILTER (
                       WHERE l.sim_date BETWEEN r.actual_start_date - INTERVAL 30 DAY
                                            AND r.actual_start_date - INTERVAL 1 DAY
                   ) AS before_utilization,
                   avg(l.utilization_pct) FILTER (
                       WHERE l.sim_date BETWEEN r.actual_start_date
                                            AND r.actual_start_date + INTERVAL 29 DAY
                   ) AS after_utilization,
                   count(*) FILTER (
                       WHERE l.sim_date BETWEEN r.actual_start_date - INTERVAL 30 DAY
                                            AND r.actual_start_date - INTERVAL 1 DAY
                   ) AS before_days,
                   count(*) FILTER (
                       WHERE l.sim_date BETWEEN r.actual_start_date
                                            AND r.actual_start_date + INTERVAL 29 DAY
                   ) AS after_days
            FROM hr.requisitions r
            JOIN hr.department_load_daily l USING (department_id)
            WHERE r.status = 'filled'
              AND r.actual_start_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY r.req_id, r.actual_start_date
        )
        SELECT req_id || ':' || printf('%.2f', 100.0 * (before_utilization - after_utilization)) AS answer
        FROM windowed
        WHERE before_days = 30 AND after_days = 30
        ORDER BY before_utilization - after_utilization DESC, req_id
        LIMIT 1
        """,
    ),
    Task(
        "AC-035",
        "T09",
        "Workforce and operating capacity",
        "hard",
        "Among departments with positive net headcount additions during 2026 H1, which department accumulated the most capacity-binding days after its last H1 employee start through 2026-07-31? Break ties alphabetically.",
        pair_guidelines(0, "department_name"),
        pair_criteria(0),
        ("hr.headcount_monthly", "hr.requisitions", "hr.department_load_daily", "hr.departments"),
        """
        WITH added AS (
            SELECT jan.department_id
            FROM hr.headcount_monthly jan
            JOIN hr.headcount_monthly jul USING (department_id)
            WHERE jan.month_start_date = DATE '2026-01-01'
              AND jul.month_start_date = DATE '2026-07-01'
              AND jul.headcount_end > jan.headcount_end
        ), last_starts AS (
            SELECT department_id, max(actual_start_date) AS last_start
            FROM hr.requisitions
            WHERE status = 'filled'
              AND actual_start_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY department_id
        ), residual AS (
            SELECT a.department_id, count(*) FILTER (WHERE l.binding) AS binding_days
            FROM added a
            JOIN last_starts s USING (department_id)
            JOIN hr.department_load_daily l
              ON l.department_id = a.department_id
             AND l.sim_date BETWEEN s.last_start AND DATE '2026-07-31'
            GROUP BY a.department_id
        )
        SELECT d.name || ':' || CAST(r.binding_days AS VARCHAR) AS answer
        FROM residual r
        JOIN hr.departments d USING (department_id)
        ORDER BY r.binding_days DESC, d.name
        LIMIT 1
        """,
    ),
    Task(
        "AC-036",
        "T09",
        "Workforce and operating capacity",
        "hard",
        "Which department had the largest percentage increase in payroll cost per head-day from 2026 Q1 to Q2? Break ties alphabetically.",
        pair_guidelines(2, "department_name"),
        pair_criteria(2),
        ("hr.payroll_runs", "hr.department_load_daily", "hr.departments"),
        """
        WITH payroll_days AS (
            SELECT p.department_id, CAST(day.value AS DATE) AS service_date,
                   p.total_cost / (date_diff('day', p.period_start, p.period_end) + 1) AS dollars
            FROM hr.payroll_runs p,
                 LATERAL generate_series(p.period_start, p.period_end, INTERVAL 1 DAY) day(value)
            WHERE p.period_end >= DATE '2026-01-01'
              AND p.period_start <= DATE '2026-06-30'
        ), quarter_rates AS (
            SELECT p.department_id,
                   CASE WHEN p.service_date < DATE '2026-04-01' THEN 'Q1' ELSE 'Q2' END AS quarter,
                   sum(p.dollars) / nullif(sum(l.headcount), 0) AS cost_per_head_day,
                   count(DISTINCT p.service_date) AS covered_days
            FROM payroll_days p
            JOIN hr.department_load_daily l
              ON l.department_id = p.department_id AND l.sim_date = p.service_date
            WHERE p.service_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            GROUP BY p.department_id, quarter
        ), changes AS (
            SELECT d.name,
                   100.0 * (q2.cost_per_head_day / nullif(q1.cost_per_head_day, 0) - 1) AS pct_change
            FROM quarter_rates q1
            JOIN quarter_rates q2 USING (department_id)
            JOIN hr.departments d USING (department_id)
            WHERE q1.quarter = 'Q1' AND q2.quarter = 'Q2'
              AND q1.covered_days = 90 AND q2.covered_days = 91
        )
        SELECT name || ':' || printf('%.2f', pct_change) AS answer
        FROM changes
        ORDER BY pct_change DESC, name
        LIMIT 1
        """,
    ),

    # 10 — ERP controls and auditability
    Task(
        "AC-037",
        "T10",
        "ERP controls and auditability",
        "easy",
        "How many memos were recorded in the public business-communications record during July 2026?",
        integer_guidelines(),
        number_criteria(0),
        ("comms.memos",),
        """
        SELECT CAST(count(*) AS VARCHAR) AS answer
        FROM comms.memos
        WHERE sim_date BETWEEN DATE '2026-07-01' AND DATE '2026-07-31'
        """,
    ),
    Task(
        "AC-038",
        "T10",
        "ERP controls and auditability",
        "hard",
        "For purchase requests whose release was rejected for aggregate exposure during 2026 H1, which request accumulated the greatest total dollars above the applicable ceiling across its rejected attempts? Break ties by request ID.",
        pair_guidelines(2, "request_id"),
        pair_criteria(2),
        ("workflow.events",),
        """
        WITH attempts AS (
            SELECT document_id AS request_id,
                   CAST(json_extract_string(detail, '$.aggregate_exposure') AS DOUBLE)
                   - CAST(json_extract_string(detail, '$.ceiling') AS DOUBLE) AS excess
            FROM workflow.events
            WHERE sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND workflow = 'procure_to_pay'
              AND document_type = 'purchase_request'
              AND event_type = 'release_purchase_order'
              AND outcome = 'rejected'
              AND reason_code = 'aggregate_exposure'
        ), totals AS (
            SELECT request_id, sum(greatest(excess, 0)) AS cumulative_excess
            FROM attempts
            GROUP BY request_id
        )
        SELECT request_id || ':' || printf('%.2f', cumulative_excess) AS answer
        FROM totals
        ORDER BY cumulative_excess DESC, request_id
        LIMIT 1
        """,
    ),
    Task(
        "AC-039",
        "T10",
        "ERP controls and auditability",
        "hard",
        "Among purchase requests accepted during 2026 H1 that became purchase orders by 2026-07-31, which request had the longest request-to-order elapsed time? Break ties by request ID.",
        pair_guidelines(0, "request_id"),
        pair_criteria(0),
        ("workflow.events",),
        """
        WITH requests AS (
            SELECT correlation_id, document_id AS request_id, sim_date AS request_date
            FROM workflow.events
            WHERE workflow = 'procure_to_pay'
              AND document_type = 'purchase_request'
              AND event_type = 'request_purchase' AND outcome = 'accepted'
              AND sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
            QUALIFY row_number() OVER (
                PARTITION BY correlation_id ORDER BY sim_date, event_id
            ) = 1
        ), created AS (
            SELECT correlation_id, min(sim_date) AS created_date
            FROM workflow.events
            WHERE workflow = 'procure_to_pay'
              AND document_type = 'purchase_order'
              AND event_type = 'purchase_order_created' AND outcome = 'accepted'
              AND sim_date <= DATE '2026-07-31'
            GROUP BY correlation_id
        )
        SELECT r.request_id || ':' || CAST(date_diff('day', r.request_date, c.created_date) AS VARCHAR) AS answer
        FROM requests r
        JOIN created c USING (correlation_id)
        ORDER BY date_diff('day', r.request_date, c.created_date) DESC, r.request_id
        LIMIT 1
        """,
    ),
    Task(
        "AC-040",
        "T10",
        "ERP controls and auditability",
        "hard",
        "Independently reconstruct the unit commitments cited by 2026 H1 SKU-discontinuation rejections at the time each reference was first cited for that SKU. Which SKU had the most deduplicated inbound, forecast, and still-open customer-demand units combined? Break ties by SKU.",
        pair_guidelines(0, "sku"),
        pair_criteria(0),
        (
            "workflow.events",
            "ops.purchase_orders",
            "ops.po_receipts",
            "comms.forecasts",
            "wholesale.wholesale_orders",
            "wholesale.wholesale_order_items",
            "dtc.order_items",
            "ops.outbound_shipments",
        ),
        """
        WITH rejected AS (
            SELECT event_id, sim_date AS rejection_date,
                   json_extract_string(detail, '$.sku') AS sku, detail
            FROM workflow.events
            WHERE workflow = 'product_lifecycle'
              AND event_type = 'sku_discontinuation'
              AND sim_date BETWEEN DATE '2026-01-01' AND DATE '2026-06-30'
              AND outcome = 'rejected'
              AND reason_code = 'operational_commitments_open'
        ), expanded_evidence AS (
            SELECT r.event_id, r.rejection_date, r.sku, 'po' AS ref_type,
                   json_extract_string(j.value, '$') AS ref_id
            FROM rejected r, json_each(r.detail, '$.nonterminal_inbound_po_ids') j
            UNION ALL
            SELECT r.event_id, r.rejection_date, r.sku, 'forecast', json_extract_string(j.value, '$')
            FROM rejected r, json_each(r.detail, '$.positive_forecast_ids') j
            UNION ALL
            SELECT r.event_id, r.rejection_date, r.sku, 'wholesale', json_extract_string(j.value, '$')
            FROM rejected r, json_each(r.detail, '$.open_wholesale_order_ids') j
            UNION ALL
            SELECT r.event_id, r.rejection_date, r.sku, 'dtc', json_extract_string(j.value, '$')
            FROM rejected r, json_each(r.detail, '$.open_dtc_order_ids') j
        ), evidence AS (
            SELECT * EXCLUDE (occurrence)
            FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY sku, ref_type, ref_id
                    ORDER BY rejection_date, event_id
                ) AS occurrence
                FROM expanded_evidence
            ) x
            WHERE occurrence = 1
        ), evidence_units AS (
            SELECT e.sku, e.ref_type, e.ref_id,
                   CASE e.ref_type
                       WHEN 'po' THEN greatest(p.qty - coalesce((
                           SELECT sum(r.qty_received + r.qty_damaged)
                           FROM ops.po_receipts r
                           WHERE r.po_id = p.po_id AND r.sku = e.sku
                             AND r.received_date < e.rejection_date
                       ), 0), 0)
                       WHEN 'forecast' THEN f.forecast_units
                       WHEN 'wholesale' THEN greatest(
                           coalesce((
                               SELECT sum(i.qty)
                               FROM wholesale.wholesale_order_items i
                               WHERE i.wholesale_order_id = e.ref_id AND i.sku = e.sku
                           ), CASE WHEN wo.sku = e.sku THEN wo.qty_ordered ELSE 0 END)
                           - coalesce((
                               SELECT sum(s.qty)
                               FROM ops.outbound_shipments s
                               WHERE s.order_id = e.ref_id AND s.sku = e.sku
                                 AND s.channel = 'wholesale'
                                 AND s.ship_date < e.rejection_date
                           ), 0), 0)
                       WHEN 'dtc' THEN greatest(
                           coalesce((
                               SELECT sum(i.qty) FROM dtc.order_items i
                               WHERE i.order_id = e.ref_id AND i.sku = e.sku
                           ), 0) - coalesce((
                               SELECT sum(s.qty) FROM ops.outbound_shipments s
                               WHERE s.order_id = e.ref_id AND s.sku = e.sku
                                 AND s.channel = 'dtc'
                                 AND s.ship_date < e.rejection_date
                           ), 0), 0)
                   END AS units
            FROM evidence e
            LEFT JOIN ops.purchase_orders p
              ON e.ref_type = 'po' AND p.po_id = e.ref_id AND p.sku = e.sku
            LEFT JOIN comms.forecasts f
              ON e.ref_type = 'forecast' AND f.forecast_id = e.ref_id AND f.sku = e.sku
            LEFT JOIN wholesale.wholesale_orders wo
              ON e.ref_type = 'wholesale' AND wo.wholesale_order_id = e.ref_id
        ), totals AS (
            SELECT sku, sum(coalesce(units, 0)) AS blocked_units
            FROM evidence_units
            GROUP BY sku
        )
        SELECT sku || ':' || CAST(blocked_units AS VARCHAR) AS answer
        FROM totals
        ORDER BY blocked_units DESC, sku
        LIMIT 1
        """,
    ),
]


def generate() -> list[dict[str, Any]]:
    connection = duckdb.connect(str(DB_PATH), read_only=True)
    records: list[dict[str, Any]] = []
    try:
        observed_cutoff = connection.execute(
            "SELECT CAST(max(sim_date) AS VARCHAR) FROM finance.pnl_daily"
        ).fetchone()[0]
        if observed_cutoff != SNAPSHOT_CUTOFF:
            raise ValueError(
                f"Expected source snapshot through {SNAPSHOT_CUTOFF}, found {observed_cutoff}"
            )
        for task in TASKS:
            try:
                rows = connection.execute(task.answer_sql).fetchall()
            except duckdb.Error as error:
                raise ValueError(f"{task.task_id}: answer query failed: {error}") from error
            if len(rows) != 1 or len(rows[0]) != 1:
                raise ValueError(
                    f"{task.task_id}: answer query must return one row and one column; got {rows!r}"
                )
            answer = rows[0][0]
            if answer is None:
                answer = ""
            answer = str(answer)
            records.append(
                {
                    "task_id": task.task_id,
                    "topic_id": task.topic_id,
                    "topic": task.topic,
                    "level": task.level,
                    "question": " ".join(task.question.split()),
                    "guidelines": " ".join(task.guidelines.split()),
                    "answer_criteria": task.answer_criteria,
                    "answer": answer,
                    "snapshot_cutoff": SNAPSHOT_CUTOFF,
                    "context_files": PUBLIC_CONTEXT,
                    "source_tables": list(task.source_tables),
                }
            )
    finally:
        connection.close()
    return records


def load_contracts() -> dict[str, dict[str, Any]]:
    contracts: dict[str, dict[str, Any]] = {}
    for line_number, line in enumerate(CONTRACTS_PATH.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            contract = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError(f"contracts.jsonl:{line_number}: invalid JSON: {error}") from error
        task_id = contract.get("task_id")
        if not isinstance(task_id, str) or not re.fullmatch(r"AC-\d{3}", task_id):
            raise ValueError(f"contracts.jsonl:{line_number}: invalid task_id {task_id!r}")
        if task_id in contracts:
            raise ValueError(f"contracts.jsonl:{line_number}: duplicate contract for {task_id}")
        contracts[task_id] = contract
    return contracts


def validate_contracts(records: list[dict[str, Any]], contracts: dict[str, dict[str, Any]]) -> None:
    task_ids = {record["task_id"] for record in records}
    if set(contracts) != task_ids:
        missing = sorted(task_ids - set(contracts))
        extra = sorted(set(contracts) - task_ids)
        raise ValueError(f"Contract/task mismatch; missing={missing}, extra={extra}")
    for record in records:
        task_id = record["task_id"]
        contract = contracts[task_id]
        if contract.get("contract_version") != 1:
            raise ValueError(f"{task_id}: contract_version must be 1")
        missing = CONTRACT_SECTIONS - set(contract)
        if missing:
            raise ValueError(f"{task_id}: contract is missing sections {sorted(missing)}")
        authority = contract["authority"]
        if not isinstance(authority, list) or not authority:
            raise ValueError(f"{task_id}: authority must be a non-empty list")
        authority_tables = {item.get("table") for item in authority if isinstance(item, dict)}
        undeclared = set(record["source_tables"]) - authority_tables
        if undeclared:
            raise ValueError(f"{task_id}: source tables absent from contract authority: {sorted(undeclared)}")
        answer = contract["answer"]
        if answer.get("shape") != record["answer_criteria"].get("type"):
            raise ValueError(f"{task_id}: contract answer shape disagrees with answer criteria")
        if answer.get("decimals") != record["answer_criteria"].get("decimals"):
            raise ValueError(f"{task_id}: contract decimals disagree with answer criteria")
        if contract["gold"].get("answer") != record["answer"]:
            raise ValueError(
                f"{task_id}: generated answer {record['answer']!r} disagrees with "
                f"contract gold {contract['gold'].get('answer')!r}"
            )


def validate(records: list[dict[str, Any]], contracts: dict[str, dict[str, Any]]) -> None:
    if len(records) != 40:
        raise ValueError(f"Expected 40 tasks, found {len(records)}")
    if len({record["task_id"] for record in records}) != 40:
        raise ValueError("Task IDs are not unique")
    topics: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        topics.setdefault(record["topic_id"], []).append(record)
        if record["answer"] == "Not Applicable":
            raise ValueError(f"{record['task_id']}: generated a Not Applicable gold answer")
        if any(table.startswith(("ground_truth.", "sim.")) for table in record["source_tables"]):
            raise ValueError(f"{record['task_id']}: restricted schema present in source tables")
        criteria = record["answer_criteria"]
        answer = record["answer"]
        decimals = criteria.get("decimals")
        if criteria["type"] == "number":
            pattern = r"^-?\d+$" if decimals == 0 else rf"^-?\d+\.\d{{{decimals}}}$"
            if not re.fullmatch(pattern, answer):
                raise ValueError(f"{record['task_id']}: {answer!r} does not match {pattern!r}")
        elif criteria["type"] in {"label:number", "number:number"}:
            if answer.count(":") != 1:
                raise ValueError(f"{record['task_id']}: expected one colon in {answer!r}")
            left, right = answer.split(":")
            if not left:
                raise ValueError(f"{record['task_id']}: empty left pair component")
            pattern = r"^-?\d+$" if decimals == 0 else rf"^-?\d+\.\d{{{decimals}}}$"
            if not re.fullmatch(pattern, right):
                raise ValueError(f"{record['task_id']}: {right!r} does not match {pattern!r}")
        elif criteria["type"] == "label:label:number":
            if answer.count(":") != 2:
                raise ValueError(f"{record['task_id']}: expected two colons in {answer!r}")
            first, second, right = answer.split(":")
            if not first or not second:
                raise ValueError(f"{record['task_id']}: empty triple label component")
            pattern = r"^-?\d+$" if decimals == 0 else rf"^-?\d+\.\d{{{decimals}}}$"
            if not re.fullmatch(pattern, right):
                raise ValueError(f"{record['task_id']}: {right!r} does not match {pattern!r}")
        elif criteria["type"] == "list[string]":
            if answer.startswith("[") or answer.endswith("]"):
                raise ValueError(f"{record['task_id']}: list answer must not use brackets")
            if answer and any(not item.strip() for item in answer.split(",")):
                raise ValueError(f"{record['task_id']}: list answer has an empty element")
            if criteria.get("element_type") == "label:number":
                pattern = r"^-?\d+$" if decimals == 0 else rf"^-?\d+\.\d{{{decimals}}}$"
                for item in answer.split(",") if answer else []:
                    if item.count(":") != 1:
                        raise ValueError(
                            f"{record['task_id']}: expected one colon in list element {item!r}"
                        )
                    left, right = (component.strip() for component in item.split(":"))
                    if not left or not re.fullmatch(pattern, right):
                        raise ValueError(
                            f"{record['task_id']}: list element {item!r} does not match "
                            f"{{label}}:{pattern}"
                        )
        elif not answer:
            raise ValueError(f"{record['task_id']}: string answer is empty")
    if len(topics) != 10:
        raise ValueError(f"Expected 10 topics, found {len(topics)}")
    for topic_id, tasks in topics.items():
        levels = [task["level"] for task in tasks]
        if levels.count("easy") != 1 or levels.count("hard") != 3:
            raise ValueError(f"{topic_id}: expected 1 easy and 3 hard tasks; found {levels}")
    validate_contracts(records, contracts)


def render_markdown(records: list[dict[str, Any]]) -> str:
    lines = [
        "# Agentic Company DABstep question catalog",
        "",
        f"Gold-answer catalog generated from the public company snapshot through {SNAPSHOT_CUTOFF}.",
        "",
    ]
    current_topic = None
    for record in records:
        if record["topic_id"] != current_topic:
            current_topic = record["topic_id"]
            lines.extend([f"## {current_topic} — {record['topic']}", ""])
        answer = record["answer"] if record["answer"] else '""'
        criteria = json.dumps(record["answer_criteria"], ensure_ascii=False, sort_keys=True)
        lines.extend(
            [
                f"### {record['task_id']} · {record['level'].title()}",
                "",
                f"**Question:** {record['question']}",
                "",
                f"**Guidelines:** {record['guidelines']}",
                "",
                f"**Answer criteria:** `{criteria}`",
                "",
                f"**Gold answer:** `{answer}`",
                "",
                f"**Source tables:** {', '.join(f'`{table}`' for table in record['source_tables'])}",
                "",
            ]
        )
    return "\n".join(lines)


def file_sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def build_manifest(records: list[dict[str, Any]]) -> dict[str, Any]:
    topics = []
    for topic_id in sorted({record["topic_id"] for record in records}):
        tasks = [record for record in records if record["topic_id"] == topic_id]
        topics.append(
            {
                "topic_id": topic_id,
                "topic": tasks[0]["topic"],
                "task_count": len(tasks),
                "easy_count": sum(task["level"] == "easy" for task in tasks),
                "hard_count": sum(task["level"] == "hard" for task in tasks),
            }
        )
    return {
        "name": "Agentic Company DABstep",
        "version": "0.3.1",
        "paper": "https://arxiv.org/abs/2506.23719",
        "snapshot_cutoff": SNAPSHOT_CUTOFF,
        "task_count": len(records),
        "topic_count": len(topics),
        "difficulty_distribution": {"easy": 10, "hard": 30},
        "excluded_schemas": ["ground_truth", "sim"],
        "source_database": {
            "path": str(DB_PATH.relative_to(ROOT)),
            "bytes": DB_PATH.stat().st_size,
            "sha256": file_sha256(DB_PATH),
        },
        "context_files": PUBLIC_CONTEXT,
        "private_semantic_contracts": {
            "path": str(CONTRACTS_PATH.relative_to(ROOT)),
            "sha256": file_sha256(CONTRACTS_PATH),
            "public_context": False,
        },
        "semantic_regression_tests": {
            "path": str(SEMANTIC_TEST_PATH.relative_to(ROOT)),
            "sha256": file_sha256(SEMANTIC_TEST_PATH),
        },
        "topics": topics,
    }


def main() -> None:
    records = generate()
    contracts = load_contracts()
    validate(records, contracts)
    OUTPUT_PATH.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    MARKDOWN_PATH.write_text(render_markdown(records), encoding="utf-8")
    MANIFEST_PATH.write_text(
        json.dumps(build_manifest(records), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {len(records)} tasks to {OUTPUT_PATH}")
    print(f"Wrote human-readable catalog to {MARKDOWN_PATH}")
    print(f"Wrote benchmark manifest to {MANIFEST_PATH}")
    for record in records:
        print(f"{record['task_id']}\t{record['answer']}")


if __name__ == "__main__":
    main()
