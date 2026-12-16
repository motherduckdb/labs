"""Milestone 3: the company agent layer.

Nothing here touches the network. `FakeLLM` is a `ChatBackend` that answers from
canned payloads, so the whole weekly/monthly cadence — briefing, structured
call, validation, clamp, apply, record — runs end to end offline.

Two of the canned agents read their own briefing rather than returning a fixed
blob: Supply Chain parses the stock table to size its buys and Finance parses
the request table and its liquidity line to rule on them. That is deliberate. A
static payload would pass these tests while proving nothing about whether the
briefings actually carry decision-grade information; parsing them proves they do.

The single live smoke test is skipped unless OPENROUTER_API_KEY is present.
"""

from __future__ import annotations

import inspect
import json
import os
import re
from dataclasses import replace
from datetime import date, timedelta
from importlib import import_module

import pytest
from fixtures import seed_fixture_world

from agentic_company.action_surface import extract_attempts, find_memo_mismatches
from agentic_company.agents import (
    build_hooks,
    calibration,
    dashboard_support,
    dashboard_supply_chain,
    dashboards,
    otb,
    personas,
)
from agentic_company.agents import base
from agentic_company.agents.base import (
    AgentCallError,
    AgentRunner,
    LineStopped,
    LLMResponse,
    json_schema_for,
    persist_llm_call_records,
)
from agentic_company.agents.departments import (
    _record_decision,
    run_monthly_sop,
    run_weekly_agents,
)
from agentic_company.agents.schemas import (
    AccountCommitment,
    CEODecision,
    DMWeeklyTurn,
    FinancePlan,
    FinanceRulingPlan,
    MarketingPlan,
    ProductPlan,
    SalesPlan,
    SupplyPlan,
)
from agentic_company.config import Settings
from agentic_company.genesis import BrandPortfolio, CommercialPlan
from agentic_company.db.migrate import init_db
from agentic_company.erp.audit import record_event
from agentic_company.simulation import run_tick

START_DATE = date(2026, 3, 2)  # a Monday, and the first Monday of March


def build_world(tmp_path, name: str = "agents.duckdb", start: date = START_DATE):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, start)
    return conn


def settings(on_error: str = "halt") -> Settings:
    """Test settings. `on_error` is spelled out wherever a test depends on it."""
    s = Settings()
    s.agents.on_error = on_error
    return s


def degrading() -> Settings:
    """Settings for the dev-only policy that carries on past a failure."""
    return settings(on_error="degrade")


# ================================================================ the fake backend


class FakeLLM:
    """A `ChatBackend` that answers from canned payloads, keyed by model name.

    A payload may be a dict (returned as-is) or a callable taking the rendered
    user message and returning a dict. Unknown models raise, which is how the
    tests exercise the failure path.
    """

    def __init__(self, payloads: dict[str, object], *, poison: set[str] | None = None):
        self.payloads = payloads
        self.poison = set(poison or ())
        self.calls: list[tuple[str, str]] = []  # (schema name, content sent back)

    def complete(self, *, model, messages, response_format, max_tokens) -> LLMResponse:
        user_content = next(
            (m["content"] for m in reversed(messages) if m["role"] == "user"), ""
        )
        name = (response_format or {}).get("json_schema", {}).get("name", "")
        if not name:
            # No `response_format` means the runner fell back to the prompt-only
            # path, so identify the schema the way a real model would there —
            # by reading the schema embedded in the prompt.
            name = next(
                (n for n in self.payloads if f'"title": "{n}"' in user_content), ""
            )

        if name in self.poison:
            # One bad answer, then behave. Proves the retry loop feeds the
            # validation errors back and recovers rather than giving up.
            self.poison.discard(name)
            content = "Sure! Here's the plan:\n{ this is not json at all "
            self.calls.append((name, content))
            return LLMResponse(content=content, model=model, finish_reason="stop")

        if name not in self.payloads:
            raise RuntimeError(f"FakeLLM has no canned payload for {name!r}")

        payload = self.payloads[name]
        if callable(payload):
            payload = payload(user_content)
        content = json.dumps(payload, default=str)
        self.calls.append((name, content))
        return LLMResponse(
            content=content,
            model=model,
            finish_reason="stop",
            input_tokens=len(user_content) // 4,
            output_tokens=len(content) // 4,
        )


# ---------------------------------------------------------------- canned decisions

FIXTURE_SKUS = [
    "SKU-0101", "SKU-0102", "SKU-0103", "SKU-0104", "SKU-0201",
    "SKU-0202", "SKU-0203", "SKU-0301", "SKU-0302", "SKU-0303",
]

_MONEY = re.compile(r"\$([\d,]+(?:\.\d+)?)")
_STOCK_ROW = re.compile(
    r"^\|\s*(SKU-\d+)\s*\|\s*([\d,]+)\s*\|\s*([\d,]+)\s*\|\s*([\d,.]+)\s*\|"
    r"\s*(W\d+|M\d+|—)\s*\|",
    re.MULTILINE,
)
_EXCEPTION_ROW = re.compile(
    r"^\|\s*(POR-[\d-]+)\s*\|\s*(\w+)\s*\|\s*(SKU-\d+)\s*\|\s*([\d,]+)\s*\|\s*(\w+)\s*\|"
    r"\s*\$([\d,]+)\s*\|\s*\$([\d,]+)",
    re.MULTILINE,
)
_REQ_ID = re.compile(r"\b(REQ-[\w-]+)\b")


def _section(briefing: str, heading: str) -> str:
    """The briefing text under `heading`, up to the next heading."""
    start = briefing.find(heading)
    if start < 0:
        return ""
    rest = briefing[start + len(heading) :]
    end = rest.find("\n## ")
    return rest if end < 0 else rest[:end]


def _n(text: str) -> float:
    return float(text.replace(",", "")) if text and text != "—" else 0.0


def canned_supply_plan(briefing: str) -> dict:
    """Read the projection grid and buy the SKUs that are running short.

    A reorder-point policy off the numbers the briefing actually shows: order
    when the projected net position covers under 100 days, up to a 165-day
    target. Same shape as the rules-only planner, but sourced from the markdown
    rather than from SQL.

    Scoped to the net-position section rather than the whole briefing: other
    tables key on a SKU too (the S&OP plan lists one row per SKU per month), and
    matching those would invent orders from forecast numbers.
    """
    orders = []
    dispositions = []
    has_reorder_surface = "## Reorders due" in briefing
    reorder_rows = re.findall(
        r"^- (SKU-[\w-]+): [^;]+; ([\d,]+) via (.+?)(?: at \$[^,]*)?,",
        _section(briefing, "## Reorders due"),
        re.MULTILINE,
    )
    for sku, qty_text, supplier_id in reorder_rows:
        if supplier_id == "no supplier":
            dispositions.append(
                {
                    "sku": sku,
                    "action": "escalate",
                    "reason": "supplier_unavailable",
                    "explanation": "The candidate has no eligible supplier.",
                }
            )
            continue
        orders.append(
            {
                "sku": sku,
                "qty": int(_n(qty_text)),
                "supplier_id": supplier_id,
                "freight": "ocean",
                "needed_by": None,
            }
        )
    if not has_reorder_surface:
        for match in _STOCK_ROW.finditer(
            _section(briefing, "## Projected net position")
        ):
            sku, position_text, _on_hand, rate, _first_short = match.groups()
            daily = _n(rate)
            if daily <= 0:
                continue
            position = _n(position_text)
            if position >= daily * 100:
                continue
            qty = int(max(2000, daily * 165 - position))
            orders.append(
                {
                    "sku": sku,
                    "qty": qty,
                    "supplier_id": "SUP-001" if sku < "SKU-0200" else "SUP-002",
                    "freight": "ocean",
                    "needed_by": None,
                }
            )
    return {
        "purchase_orders": orders,
        "replenishment_dispositions": dispositions,
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "expedite_skus": [],
        "rationale": (
            "Position is under 100 days of cover on these lines and the pipeline "
            "is ten weeks. I would rather sit on the excess than explain a stockout."
        ),
        "memo_summary": f"Raised {len(orders)} buy request(s) against the current plan.",
    }


def canned_finance_plan(briefing: str) -> dict:
    """Set the month's open-to-buy off available liquidity, then rule on the
    exceptions: approve while there is room, deny the rest. Also approve every
    pending requisition."""
    liquidity_match = re.search(r"Available liquidity: \$([\d,]+)", briefing)
    liquidity = _n(liquidity_match.group(1)) if liquidity_match else 0.0
    otb = round(liquidity * 0.35, 2)

    remaining_match = re.search(r"Remaining: \$([\d,]+)", briefing)
    remaining = _n(remaining_match.group(1)) if remaining_match else 0.0

    approved, denied = [], []
    for match in _EXCEPTION_ROW.finditer(briefing):
        request_id, _why, _sku, _qty, _mode, landed, _deposit = match.groups()
        amount = _n(landed)
        if amount <= remaining:
            remaining -= amount
            approved.append(request_id)
        else:
            denied.append(request_id)

    return {
        "inventory_otb": otb,
        "approved_po_ids": approved,
        "denied_po_ids": denied,
        "approved_req_ids": list(dict.fromkeys(_REQ_ID.findall(briefing))),
        "denied_req_ids": [],
        "loan_request": None,
        "cash_notes": "Held back against the deposit run and the minimum buffer.",
        "rationale": "Deposits go out ten weeks before anything sells. Buffer holds.",
        "memo_summary": (
            f"Open-to-buy set at ${otb:,.0f}. Approved {len(approved)}, "
            f"denied {len(denied)} exception(s)."
        ),
    }


def canned_finance_policy_plan(briefing: str) -> dict:
    """Policy-only half of the split Finance cadence."""
    plan = canned_finance_plan(briefing)
    return {
        key: plan[key]
        for key in (
            "inventory_otb",
            "loan_request",
            "rationale",
            "memo_summary",
        )
    }


def canned_finance_ruling_plan(briefing: str) -> dict:
    """Exception-only half of the split Finance cadence."""
    plan = canned_finance_plan(briefing)
    return {
        key: plan[key]
        for key in (
            "approved_po_ids",
            "denied_po_ids",
            "approved_req_ids",
            "denied_req_ids",
            "cash_notes",
            "rationale",
            "memo_summary",
        )
    }


def canned_marketing_plan(_briefing: str = "") -> dict:
    return {
        # Defaults are 2000/1800/300 per day. This halves paid social and holds
        # the other two, which is what the engine-params test checks for.
        "spend_by_channel": {
            "paid_social": 7_000.0,
            "paid_search": 12_600.0,
            "affiliate": 2_100.0,
        },
        "promos": [],
        "email_sends_per_week": 2,
        "rationale": "Paid social ROAS is below the rest of the mix; halving it.",
        "memo_summary": "Cut paid social to $1k/day, held search and affiliate flat.",
    }


CANNED_WAREHOUSE = {
    "shifts": 2,
    "receiving_priority_policy": {
        "mode": "sku_sequence",
        "sku_sequence": ["SKU-0101", "SKU-0102"],
    },
    "ship_speed_target_days": 2.0,
    "escalations": ["Dead stock is eating pallets; need a liquidation decision."],
    "rationale": "Utilisation is climbing and I would rather add the shift early.",
    "memo_summary": "Running two shifts this week to clear the dock.",
}

CANNED_CEO = {
    "quarterly_goal": "Grow net revenue 15% without breaching the cash buffer.",
    "budget_envelopes": {"marketing": 500_000.0, "supply_chain": 2_000_000.0},
    "launch_approvals": ["Ember"],
    "launch_rejections": [],
    "capex_authorizations": [],
    "headcount_requests": [
        {
            "department_id": "DEPT-WAREHOUSE",
            "role_title": "Warehouse Associate",
            "headcount": 2,
            "salary": 48_000.0,
            "justification": "Two shifts need bodies before peak.",
        },
        {
            # Finance's own team must be scalable like anyone else's.
            "department_id": "DEPT-FINANCE",
            "role_title": "Financial Analyst",
            "headcount": 1,
            "salary": 108_000.0,
            "justification": "The close is taking too long and the CFO is the bottleneck.",
        },
    ],
    "cx_refund_leniency": 0.6,
    "rationale": "The core is funding the growth. Ember is the bet worth taking.",
    "memo_summary": "Goal is 15% growth. Marketing has $500k. Ember is approved.",
}

CANNED_SALES = {
    "account_commitments": [
        {
            "account_id": "ACC-001",
            "sku": "SKU-0101",
            # Monthly account volume; ERP contract terms remain authoritative.
            "committed_units": 1800,
        }
    ],
    "channel_forecasts": [
        {
            "channel": "wholesale",
            "forecast_month": "2026-04-01",
            "forecast_units": 42_000,
            "forecast_revenue": 880_000.0,
        }
    ],
    "at_risk_accounts": [],
    "rationale": "Meridian will re-review in Q3; service has to be visible before then.",
    "memo_summary": "Committed 1.8k monthly units of Slate to Meridian.",
}


def canned_product_plan(_briefing: str = "") -> dict:
    """Forecasts with the designed bias baked in: established lines under, the
    launch cohort well over."""
    return {
        "market_gap_notes": "Nothing in the assortment reads as gift-ready.",
        "sku_forecasts": [
            {"sku": sku, "forecast_month": "2026-04-01",
             "forecast_units": units, "confidence": 0.6}
            for sku, units in zip(
                FIXTURE_SKUS,
                [13_000, 15_000, 4_000, 3_200, 6_800, 1_100, 2_600, 5_800, 3_400, 2_100],
                strict=True,
            )
        ],
        "platform_proposals": [],
        "platform_review": {
            "decision": "defer",
            "reason": "The fixture prioritizes the existing variant pipeline.",
            "revisit_date": "2099-01-01",
        },
        "product_variant_proposals": [
            {
                "product_id": "PRD-001",
                "variant_name": "Ember",
                "target_price": 42.0,
                "rationale": "A warm product variant for Q4 gifting on tooling we already own.",
            }
        ],
        "discontinuations": [],
        "rationale": "Held the core to last year's comp; Ember is the growth line.",
        "memo_summary": "April plan is on the table. Proposing Ember on the bottle platform.",
    }


def canned_weekly_exception_plan(briefing: str) -> dict:
    """Dispose of every exception the briefing lists, and act on none of them.

    The weekly turn only runs when something is waiting, so a canned answer has
    to be able to answer *any* exception list. Reading the subjects back out of
    the rendered briefing keeps this generic; the action fields stay empty so a
    full-cadence test does not acquire accounts or retire SKUs as a side effect.
    """
    dispositions = [
        {
            "category": category,
            "subject": subject,
            "disposition": "accepted_failure",
            "explanation": "Noted this week; handling it on the monthly plan.",
        }
        for category, subject in re.findall(
            r"^- `([a-z_]+)` \*\*(.+?)\*\* —", briefing, re.MULTILINE
        )
    ]
    return {
        "exception_dispositions": dispositions[:6],
        "rationale": "Nothing this week needs an immediate typed action.",
        "memo_summary": "Reviewed the week's exceptions; no action taken.",
    }


def full_payloads() -> dict[str, object]:
    return {
        "SalesWeeklyPlan": canned_weekly_exception_plan,
        "ProductWeeklyPlan": canned_weekly_exception_plan,
        "SupplyPlan": canned_supply_plan,
        "FinancePlan": canned_finance_plan,
        "FinancePolicyPlan": canned_finance_policy_plan,
        "FinanceRulingPlan": canned_finance_ruling_plan,
        "MarketingPlan": canned_marketing_plan,
        "WarehousePlan": CANNED_WAREHOUSE,
        "CEODecision": CANNED_CEO,
        "LowRunwayCEODecision": {
            **CANNED_CEO,
            "liquidity_stance": {
                "posture": "preserve",
                "rationale": "Protect the cash buffer while operations recover.",
            },
        },
        "SalesPlan": CANNED_SALES,
        "ProductPlan": canned_product_plan,
    }


# ================================================================ dashboards


def test_dashboard_dispatch_is_owned_by_one_module_per_role():
    """Keep role SQL out of the public facade and out of other roles' modules."""
    expected_modules = {
        role: f"agentic_company.agents.dashboard_{role}" for role in dashboards.ROLES
    }

    assert set(dashboards.RENDERERS) == set(dashboards.ROLES)
    assert {
        role: renderer.__module__
        for role, renderer in dashboards.RENDERERS.items()
    } == expected_modules
    for role, renderer in dashboards.RENDERERS.items():
        assert getattr(dashboards, f"render_{role}") is renderer


def _role_owned_query_surfaces() -> dict[str, set[str]]:
    """Tables queried directly by each role module."""
    return {
        "ceo": {
            "comms.memos",
            "finance.cash_daily",
            "finance.kpi_daily",
            # `finance.pnl_daily` is not listed here: the P&L comparison comes
            # from `financial_review.pnl_window`, so the query lives in that
            # shared helper and not in this module's own source. The runtime
            # surface test still covers the read.
            # The facility panel reads back the CEO's own approved expansions to
            # show what is already bought and still being built.
            "ground_truth.decisions",
            "ground_truth.params_daily",
            "ground_truth.forecast_calibration",
            "hr.department_load_daily",
            "hr.departments",
            "hr.requisitions",
            "ops.inventory_snapshots",
            "ops.po_requests",
            "ops.supplier_quote_commitments",
            "ops.warehouse_shifts",
            "workflow.events",
        },
        "sales": {
            "comms.forecasts",
            "dtc.order_items",
            "finance.ar_invoices",
            "finance.customer_credits",
            "finance.customer_receipts",
            "ops.order_allocations",
            "ops.outbound_shipments",
            "ops.inventory_snapshots",
            "wholesale.chargebacks",
            "wholesale.account_prospects",
            "wholesale.commitment_changes",
            "wholesale.line_reviews",
            "wholesale.placements",
            "wholesale.retail_accounts",
            "wholesale.retail_sellthrough_weekly",
            "wholesale.wholesale_order_items",
            "wholesale.wholesale_orders",
            "wholesale.wholesale_shipments",
            "workflow.events",
        },
        "product": {
            "catalog.products",
            "catalog.skus",
            "catalog.tooling_assets",
            "dtc.order_items",
            "hr.department_load_daily",
            "ops.inventory_snapshots",
            "ops.order_allocations",
            "ops.outbound_shipments",
            "ops.product_development_queue",
            "ops.supplier_quote_commitments",
            "wholesale.wholesale_order_items",
            "wholesale.wholesale_orders",
            "wholesale.wholesale_shipments",
            "workflow.events",
        },
        "marketing": {
            "catalog.skus",
            "dtc.order_items",
            "dtc.orders",
            "dtc.web_sessions_daily",
            "finance.kpi_daily",
            "ground_truth.params_daily",
            "hr.department_load_daily",
            "marketing.ad_spend_daily",
            "marketing.campaigns",
            "ops.inventory_snapshots",
            "ops.order_allocations",
            "ops.outbound_shipments",
            "workflow.events",
        },
        "supply_chain": {
            "catalog.sku_supplier_terms",
            "catalog.skus",
            "catalog.suppliers",
            # Supplier quality reaches the customer as defective returns, so the
            # planner who can second-source reads that share.
            "dtc.returns",
            # Days of inventory on hand is this desk's own KPI, read from the
            # daily close rather than recomputed in the briefing.
            "finance.kpi_daily",
            "ground_truth.params_daily",
            "hr.department_load_daily",
            "ops.inbound_containers",
            "ops.inventory_snapshots",
            "ops.po_requests",
            "ops.supplier_risk_daily",
            "ops.supplier_quote_commitments",
            "ops.supplier_qualifications",
            "ops.warehouse_shifts",
            "wholesale.wholesale_orders",
            "workflow.events",
        },
        "warehouse": {
            "dtc.order_items",
            "finance.gl_entries",
            "ground_truth.decisions",
            "ground_truth.params_daily",
            "hr.departments",
            "ops.inbound_containers",
            "ops.inventory_snapshots",
            "ops.order_allocations",
            "ops.outbound_shipments",
            "ops.po_receipts",
            "ops.purchase_orders",
            "ops.warehouse_shifts",
            "wholesale.wholesale_order_items",
            "wholesale.wholesale_orders",
            "wholesale.wholesale_shipments",
            "workflow.events",
        },
        "finance": {
            "catalog.suppliers",
            "finance.ap_bills",
            "finance.ar_invoices",
            "finance.cash_daily",
            "finance.customer_credits",
            "finance.customer_receipts",
            "finance.debt_facilities",
            "finance.gl_entries",
            "finance.kpi_daily",
            "finance.o2c_journal_links",
            # `finance.pnl_daily` is read through `financial_review.pnl_window`,
            # the same shared helper the CEO briefing uses, so it is not part of
            # this module's own query surface.
            "ground_truth.params_daily",
            "hr.department_load_daily",
            "hr.headcount_reductions",
            "hr.requisitions",
            # Finance rules on inventory buys, so the ruling section shows the
            # stocked-out SKU count and last week's unshipped wholesale demand
            # — the service facts a demand-grounds denial has to survive.
            "ops.inventory_snapshots",
            "ops.po_requests",
            "ops.supplier_quote_commitments",
            "wholesale.wholesale_orders",
            "workflow.events",
        },
    }


def test_each_role_module_has_an_explicit_query_surface():
    """A role cannot start reading a new table without changing this policy."""
    allowed = _role_owned_query_surfaces()

    assert set(allowed) == set(dashboards.ROLES)
    for role, expected_tables in allowed.items():
        module = import_module(f"agentic_company.agents.dashboard_{role}")
        actual_tables = {
            table.lower()
            for table in re.findall(
                r"\b(?:FROM|JOIN)\s+([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)",
                inspect.getsource(module),
                flags=re.IGNORECASE,
            )
            if not table.lower().startswith("agentic_company.")
        }
        assert actual_tables == expected_tables, role


def test_each_role_runtime_query_surface_stays_within_its_purview(tmp_path):
    """Include shared helpers when enforcing which tables a role can read."""

    class RecordingConnection:
        def __init__(self, conn):
            self.conn = conn
            self.tables: set[str] = set()

        def execute(self, sql, parameters=None):
            self.tables.update(
                table.lower()
                for table in re.findall(
                    r"\b(?:FROM|JOIN)\s+([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)",
                    sql,
                    flags=re.IGNORECASE,
                )
            )
            if parameters is None:
                return self.conn.execute(sql)
            return self.conn.execute(sql, parameters)

    # Dispatch appends the board-accountability block for every role: its own
    # KPI target and last verdict, and for the CEO the minute and the whole
    # graded scorecard.
    shared_helper_tables = {
        "ceo": {
            # The consolidated marginal-spend counterfactual reuses the live
            # DTC response model. These are model inputs, not a new department
            # view exposed in prose.
            "catalog.products",
            "catalog.skus",
            "catalog.sku_supplier_terms",
            "catalog.suppliers",
            "comms.board_minutes",
            "comms.department_kpis",
            "comms.handoffs",
            "dtc.customers",
            "dtc.web_sessions_daily",
            "finance.ap_bills",
            "finance.gl_entries",
            "ground_truth.decisions",
            "ground_truth.dm_events",
            "marketing.ad_spend_daily",
            "marketing.campaigns",
            "ops.order_allocations",
            # HR's staffing proposals are derived for the CEO's ruling: the
            # published loads, the pipeline of reqs and reductions already in
            # flight, and — for departments whose work scales with volume —
            # planned demand against demand just served.
            "hr.headcount_reductions",
            "comms.forecasts",
            "dtc.order_items",
            "wholesale.wholesale_order_items",
            # Approving a launch is worth little if development cannot start it,
            # so the slot outlook shows the queue behind the approvals.
            "ops.product_development_queue",
            "ops.purchase_orders",
            "sim.state",
        },
        "sales": {
            "comms.department_kpis",
            "comms.handoffs",
            "comms.memos",
            "catalog.skus",
            "ground_truth.decisions",
            "ground_truth.dm_events",
            "hr.department_load_daily",
            "hr.departments",
            "ops.purchase_orders",
            "marketing.campaigns",
            # The commitment supply gaps size a door's weeks of cover off the
            # resolved sellthrough constant, not off a number Sales can pick.
            "ground_truth.params_daily",
            "sim.state",
            "wholesale.commitment_changes",
        },
        "product": {
            "comms.department_kpis",
            "comms.handoffs",
            "comms.memos",
            "comms.forecasts",
            "ground_truth.decisions",
            "sim.state",
        },
        "marketing": {
            # Shadow economics uses the live catalog/event response model;
            # customer identities and ledger values are not rendered.
            "catalog.products",
            "comms.department_kpis",
            "comms.handoffs",
            "comms.memos",
            # operating_policy sizes the standing email cadence off the list.
            "dtc.customers",
            "finance.gl_entries",
            "ground_truth.dm_events",
            "hr.departments",
            "marketing.email_sends",
            "ground_truth.decisions",
            "sim.state",
        },
        "supply_chain": {
            "comms.department_kpis",
            "comms.handoffs",
            "comms.memos",
            # Projection and SKU backlog helpers read the canonical forecast,
            # PO, reservation, and active wholesale-order facts on Supply's
            # behalf.
            "comms.forecasts",
            "dtc.order_items",
            "finance.ap_bills",
            # Planning prorates the supplier's quoted lead time by what closed
            # purchase orders actually took to reach the shelf, which is the one
            # place the receipts themselves have to be read.
            "ops.po_receipts",
            # The open-to-buy is the buying plan cut to the cash forecast, and its
            # tolerance band is held inside the release-time exposure ceiling.
            # Supply reads the envelope, not the ledger: the formulas are what
            # turn cash into the two numbers the planner is allowed to see.
            "finance.cash_daily",
            "finance.kpi_daily",
            "finance.pnl_daily",
            "ground_truth.decisions",
            "ground_truth.dm_events",
            "marketing.campaigns",
            "ops.order_allocations",
            "ops.purchase_orders",
            "sim.state",
            # The planning grid draws its trailing rate from what customers
            # ordered, not what the building managed to ship, so both channels'
            # order lines are read alongside the shipment history.
            "wholesale.wholesale_order_items",
            "wholesale.wholesale_orders",
            "wholesale.wholesale_shipments",
        },
        "warehouse": {
            "comms.department_kpis",
            "comms.handoffs",
            "comms.memos",
            # The building renders the same forward grid Planning buys against,
            # which draws its later buckets from Sales' published forecast. The
            # briefing shows the summed units, never the channel detail.
            "comms.forecasts",
            "ground_truth.decisions",
            "sim.state",
        },
        "finance": {
            "comms.department_kpis",
            "comms.handoffs",
            "comms.memos",
            "catalog.skus",
            "catalog.sku_supplier_terms",
            "dtc.order_items",
            "ground_truth.decisions",
            "finance.otb_daily",
            "ops.inventory_snapshots",
            "ops.purchase_orders",
            "sim.state",
            "wholesale.wholesale_order_items",
        },
    }
    # The direction block opens every briefing and now reads the solvency state
    # itself, because a crisis has to outrank the standing objective in the text
    # rather than arrive under "Planning notes" at the bottom. That is a company
    # fact, not a department's, so it is allowed for every role.
    # Every role already received the runway and distress lines through the
    # nudge channel, so this widens where they are read, not who reads them.
    # `finance.pnl_daily` is the distress banner's fixed-cost breakdown, which
    # this fixture is too solvent to reach.
    direction_block_tables = {
        "finance.kpi_daily",
        "finance.pnl_daily",
        "sim.distress_state",
        "sim.state",
    }
    allowed = {
        role: owned | shared_helper_tables[role] | direction_block_tables
        for role, owned in _role_owned_query_surfaces().items()
    }

    conn = build_world(tmp_path, "dashboard-surfaces.duckdb")
    try:
        for role, expected_tables in allowed.items():
            recording = RecordingConnection(conn)
            dashboards.render_briefing(
                role,
                recording,
                START_DATE,
                settings=settings(),
            )
            assert recording.tables <= expected_tables, (
                role,
                recording.tables - expected_tables,
            )
    finally:
        conn.close()


def test_every_role_renders_a_non_empty_briefing(tmp_path):
    conn = build_world(tmp_path, "dash.duckdb")
    run_tick(conn, 40, echo_sanity=False)
    monday = START_DATE + timedelta(days=40)

    for role in dashboards.ROLES:
        text = dashboards.render_briefing(role, conn, monday)
        assert text.strip(), f"{role} rendered nothing"
        assert text.lstrip().startswith("#"), f"{role} has no heading"
        # The budget is ~2500 tokens; 4 chars per token is the usual rule of thumb.
        assert len(text) < 10_000, f"{role} briefing is {len(text)} chars, too long"
    conn.close()


def record_ceo_direction(conn, sim_date):
    """Publish a CEO direction the way an S&OP cadence would."""
    _record_decision(
        conn,
        sim_date,
        "ceo",
        CEODecision(
            budget_envelopes={"marketing": 250_000.0, "supply_chain": 40_000.0},
            launch_approvals=["Trail Series"],
            cx_refund_leniency=0.4,
            rationale="Private: I am betting the quarter on the launch.",
            memo_summary=(
                "This is a growth quarter. Fund the Trail Series launch and buy "
                "the cover it needs; a flat quarter is the failure here."
            ),
        ),
        None,
    )


def test_every_role_briefing_opens_with_the_ceo_direction(tmp_path):
    """One direction, at the top of all seven briefings.

    A department that never sees the CEO's priorities optimizes its own local
    number, which is exactly the coordination failure the section exists to
    prevent — so this asserts placement, not merely presence.
    """
    conn = build_world(tmp_path, "direction.duckdb")
    run_tick(conn, 40, echo_sanity=False)
    monday = START_DATE + timedelta(days=40)
    record_ceo_direction(conn, monday - timedelta(days=5))

    for role in dashboards.ROLES:
        text = dashboards.render_briefing(
            role, conn, monday, settings=advisory_settings()
        )
        opening = text[:1_000]
        assert "## Company direction" in opening, role
        assert "growth quarter" in opening, role
        assert "launches approved Trail Series" in opening, role
        assert "envelopes marketing $250,000" in opening, role
        # The CEO outranks the house default, so it is not enough that both are
        # present: the memo has to be the voice that opens the block, or a
        # direction that countermands the standing objective reads as a
        # footnote to it.
        assert opening.index("growth quarter") < opening.index(
            "**Standing objective"
        ), role
        assert len(text) < 10_000, f"{role} briefing is {len(text)} chars"
    conn.close()


def test_a_solvency_crisis_outranks_the_standing_objective(tmp_path):
    """The direction block is ordered by authority, not by what is constant.

    A department being wound down used to read a briefing that opened by telling
    it to grow and closed, under "Planning notes", with the news that the company
    was closing. Position is the only thing that carries precedence in a text
    briefing, so the crisis has to be above the objective it contradicts.
    """
    conn = build_world(tmp_path, "direction-crisis.duckdb")
    run_tick(conn, 40, echo_sanity=False)
    monday = START_DATE + timedelta(days=40)
    record_ceo_direction(conn, monday - timedelta(days=5))

    conn.execute(
        "INSERT INTO sim.distress_state (id, in_distress, consecutive_exit_weeks,"
        " runway_days, daily_fixed_burn, available_liquidity, min_cash_buffer)"
        " VALUES (1, TRUE, 0, 40, 50000, 900000, 750000)"
    )
    distressed = dashboard_support.company_direction(conn, monday)
    assert distressed.index("DISTRESS CADENCE") < distressed.index("**CEO,")
    # Growth survives distress as a constrained objective, not as the frame the
    # distress banner is read through.
    assert "**Standing objective, currently constrained.**" in distressed
    assert distressed.index("DISTRESS CADENCE") < distressed.index(
        "**Standing objective"
    )

    profile = json.loads(
        conn.execute("SELECT company_profile FROM sim.state WHERE id = 1").fetchone()[0]
    )
    profile["endgame"] = {
        "status": "winding_down",
        "ends_on": "2026-05-23",
        "began_on": str(monday),
    }
    conn.execute(
        "UPDATE sim.state SET company_profile = ? WHERE id = 1", [json.dumps(profile)]
    )
    for role in dashboards.ROLES:
        text = dashboards.render_briefing(role, conn, monday, settings=settings())
        head = text[: text.index("**CEO,")]
        assert "The company is in wind-down." in head, role
        # Nothing standing is asserted over a company that has no next quarter.
        assert "Standing objective" not in text, role
    conn.close()


def test_the_direction_section_still_carries_growth_before_the_first_sop(tmp_path):
    """No CEO decision on file is the bootstrap case, not a missing section."""
    conn = build_world(tmp_path, "direction-bootstrap.duckdb")
    run_tick(conn, 5, echo_sanity=False)
    briefing = dashboards.render_briefing(
        "supply_chain", conn, START_DATE + timedelta(days=5), settings=settings()
    )
    assert "## Company direction" in briefing
    assert "**Standing objective — profitable growth.**" in briefing
    # The standing objective is the fallback, not a lens: it names the gates a
    # quarter has to clear to count, so a department planning against it before
    # the first S&OP aims at the same thing the run is scored on.
    assert "net leverage ≤3.0x" in briefing
    assert "No CEO direction on file yet" in briefing
    conn.close()


def test_the_supply_briefing_stays_well_inside_its_budget(tmp_path):
    """Concision is the property, not just fitting: the planner scans this.

    The band moved from 8,500 to 9,400 when three loops landed on this one
    briefing at once: the supplier defect-escape line, days of inventory on
    hand, and the projected net-position grid that replaced the days-of-supply
    table. Each is a number the planner acts on, so the budget widened rather
    than any of them being cut. The hard ceiling every role shares is 10,000
    (`test_every_role_renders_a_non_empty_briefing`); this stays below it on
    purpose, so a new section has to be argued for rather than absorbed.

    It moved again, to 9,800, for three audit disclosures rather than a section:
    that the figures are the previous day's close, that the open-to-buy carries a
    10% delegated overrun band the planner was not told about while Finance was,
    and that the S&OP grid is capped at the top fourteen SKUs. Each corrects a
    belief the briefing was previously creating, so none of the three is optional
    prose. The remaining slack against the shared ceiling is now thin: the next
    addition here has to come out of existing text.

    It moved once more, to 9,850, for one clause: the `Reorders due` price is the
    goods price, while the open-to-buy is consumed by landed cost. A planner
    reading the list as its cost against the envelope under-counts every line by
    the freight rate, which is the single arithmetic error this briefing was most
    able to cause. The clause was cut to its shortest honest form — the freight
    rates themselves are already quoted in the open-to-buy block below it — and
    the 50 chars still came out of a widened band rather than another disclosure.
    """
    conn = build_world(tmp_path, "supply-budget.duckdb")
    run_tick(conn, 40, echo_sanity=False)
    monday = START_DATE + timedelta(days=40)
    # Measure the fuller of the two shapes: a published direction, and the
    # advisory prose, both of which add to the briefing rather than replace.
    record_ceo_direction(conn, monday - timedelta(days=5))
    for mode in (settings(), advisory_settings()):
        text = dashboards.render_briefing(
            "supply_chain", conn, monday, settings=mode
        )
        assert len(text) < 9_850, (
            f"supply briefing is {len(text)} chars under "
            f"{mode.purchasing.otb_mode} open-to-buy"
        )
        # Row caps trim context, never a material exception: a single-sourced
        # SKU is one the audit gate expects its owner to be able to act on.
        single_sourced = [
            row[0]
            for row in conn.execute(
                """
                SELECT s.sku FROM catalog.skus s
                LEFT JOIN catalog.sku_supplier_terms t
                  ON t.sku = s.sku AND t.status = 'active'
                 AND t.supplier_id <> s.primary_supplier_id
                WHERE coalesce(s.is_active, true)
                GROUP BY s.sku HAVING count(DISTINCT t.supplier_id) = 0
                """
            ).fetchall()
        ]
        assert single_sourced, "fixture no longer exercises sourcing risk"
        for sku in single_sourced:
            assert sku in text, f"{sku} is single-sourced and must stay visible"
        # Concision must not have cost the planner a decision input.
        for section in (
            "## Company direction",
            "## Procurement exposure and release queue",
            "## Projected net position",
            "## Open purchase orders",
            "## Your open-to-buy",
            "## Inventory controls",
            "## Supplier risk",
            "## Supplier terms",
            "## S&OP plan",
            "## Constraints",
        ):
            assert section in text, section
    conn.close()


def test_the_planner_sees_what_a_buy_costs_the_budget(tmp_path):
    """Supply Chain sizes orders against a dollar open-to-buy, so a briefing
    that only ever shows units cannot be acted on."""
    conn = build_world(tmp_path, "landed.duckdb")
    run_tick(conn, 20, echo_sanity=False)
    text = dashboards.render_briefing(
        "supply_chain", conn, START_DATE + timedelta(days=20), settings=settings()
    )
    assert "Landed $/unit" in text

    unit_cost, = conn.execute(
        "SELECT unit_cost FROM catalog.skus WHERE sku = 'SKU-0101'"
    ).fetchone()
    # Goods plus ocean freight, which is what the budget is charged.
    ocean = otb.freight_cost_per_unit(conn, START_DATE + timedelta(days=20), "ocean")
    expected = f"${float(unit_cost) + ocean:,.2f}"
    assert expected in text, f"expected landed cost {expected} in the stock table"
    conn.close()


def test_supply_briefing_never_rolls_up_flagged_stock_or_material_shortfalls(
    tmp_path, monkeypatch
):
    conn = build_world(tmp_path, "supply-exceptions-visible.duckdb")
    snapshot = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [START_DATE],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET is_dead_stock = true, "
        "days_of_supply = 999 WHERE sim_date = ? AND sku = 'SKU-0102'",
        [snapshot],
    )
    record_event(
        conn,
        event_id="EVT-SUPPLY-UNFILLED-VISIBLE",
        sim_date=START_DATE - timedelta(days=1),
        workflow="order_to_cash",
        event_type="allocation_shortfall",
        actor_type="system",
        actor_id="fulfillment",
        causation_type="order",
        causation_id="ORDER-SUPPLY-UNFILLED",
        correlation_id="ORDER-SUPPLY-UNFILLED",
        document_type="dtc_order",
        document_id="ORDER-SUPPLY-UNFILLED",
        from_status="accepted",
        to_status="partially_allocated",
        outcome="partial",
        reason_code="inventory_shortfall",
        detail={"channel": "dtc", "sku": "SKU-0102", "shortfall_qty": 150},
    )
    monkeypatch.setattr(dashboard_supply_chain, "TOP_N_SKUS", 1)

    text = dashboards.render_briefing("supply_chain", conn, START_DATE)

    assert re.search(r"(?m)^\| SKU-0102 .*\| dead stock \|$", text)
    assert "## Material demand awaiting allocation, trailing 7 days" in text
    assert re.search(r"(?m)^\| SKU-0102 \| 150 \| 1 \|$", text)
    conn.close()


def test_supply_exception_disposition_persists_and_reaches_next_briefing(tmp_path):
    conn = build_world(tmp_path, "supply-disposition-feedback.duckdb")
    plan = {
        "purchase_orders": [],
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "cancel_purchase_order_ids": [],
        "expedite_skus": [],
        "exception_dispositions": [
            {
                "category": "stockout",
                "subject": "SKU-0602",
                "disposition": "accepted_failure",
                "explanation": (
                    "The released air PO is already the earliest recoverable "
                    "supply; another order cannot improve the outage."
                ),
            }
        ],
        "rationale": (
            "The current air PO is the earliest recovery, so the residual "
            "SKU-0602 outage is explicitly accepted this cadence."
        ),
        "memo_summary": (
            "The SKU-0602 outage remains, with the existing air PO as the "
            "earliest recovery."
        ),
    }
    payloads = full_payloads()
    payloads["SupplyPlan"] = plan
    runner = AgentRunner(settings(), backend=FakeLLM(payloads))

    run_weekly_agents(conn, settings(), START_DATE, runner)
    event = conn.execute(
        "SELECT document_id, outcome, reason_code, correlation_id "
        "FROM workflow.events "
        "WHERE event_type = 'business_exception_disposition'"
    ).fetchone()
    assert event == (
        "stockout:SKU-0602",
        "accepted",
        "accepted_failure",
        f"DEC-{START_DATE:%Y%m%d}-supply_chain",
    )

    next_cadence = START_DATE + timedelta(days=7)
    run_weekly_agents(conn, settings(), next_cadence, runner)
    attempts = extract_attempts(conn, START_DATE, next_cadence)
    first = next(
        item
        for item in attempts
        if item.sim_date == START_DATE
        and item.field == "exception_dispositions"
    )
    assert first.outcome == "accepted"
    assert first.outcome_reason == "accepted_failure"
    assert first.next_briefing_date == next_cadence
    assert first.feedback_visible is True
    conn.close()


def test_the_planner_sees_the_forecast_written_the_same_morning(tmp_path):
    """The live run planned every January Monday against an empty plan table:
    Product forecasts the *coming* month, and the briefing only queried the
    current one — so on an S&OP morning the plan it was buying against was
    invisible, and even later it showed a month that ends before anything
    ordered that day could arrive."""
    conn = build_world(tmp_path, "horizon.duckdb")
    run_tick(conn, 20, echo_sanity=False)
    sop_day = date(2026, 4, 6)  # a first Monday

    # Product's plan, written this morning, is for next month.
    _seed_forecast(conn, sop_day, date(2026, 5, 1), "SKU-0101", 41_234)
    text = dashboards.render_briefing(
        "supply_chain", conn, sop_day, settings=settings()
    )

    assert "41,234" in text, "the plan written this morning must be visible today"
    for month in ("Apr 2026", "May 2026", "Jun 2026"):
        assert month in text, f"the {month} column is missing from the horizon"
    conn.close()


def test_briefings_respect_role_purview(tmp_path):
    conn = build_world(tmp_path, "purview.duckdb")
    run_tick(conn, 40, echo_sanity=False)
    monday = START_DATE + timedelta(days=40)

    marketing = dashboards.render_briefing("marketing", conn, monday)
    assert "Credit line" not in marketing
    assert "Accounts Receivable" not in marketing

    warehouse = dashboards.render_briefing("warehouse", conn, monday)
    assert "ROAS" not in warehouse
    assert "Net income" not in warehouse

    finance = dashboards.render_briefing("finance", conn, monday)
    assert "Credit line" in finance
    conn.close()


def test_sales_and_marketing_o2c_exceptions_respect_channel_ownership(tmp_path):
    conn = build_world(tmp_path, "channel-owned-o2c.duckdb")
    sim_date = START_DATE + timedelta(days=1)
    common = {
        "sim_date": START_DATE,
        "workflow": "order_to_cash",
        "event_type": "allocation_shortfall",
        "actor_type": "system",
        "actor_id": "fulfillment",
        "causation_type": "policy",
        "from_status": "accepted",
        "to_status": "partially_allocated",
        "outcome": "partial",
        "reason_code": "inventory_shortfall",
    }
    record_event(
        conn,
        event_id="EVT-DTC-CHANNEL-OWNERSHIP",
        causation_id="DTC-CHANNEL-OWNERSHIP",
        correlation_id="DTC-CHANNEL-OWNERSHIP",
        document_type="dtc_order",
        document_id="DTC-CHANNEL-OWNERSHIP",
        detail={"channel": "dtc", "shortfall_qty": 2},
        **common,
    )
    record_event(
        conn,
        event_id="EVT-WHOLESALE-CHANNEL-OWNERSHIP",
        causation_id="WHOLESALE-CHANNEL-OWNERSHIP",
        correlation_id="WHOLESALE-CHANNEL-OWNERSHIP",
        document_type="wholesale_order",
        document_id="WHOLESALE-CHANNEL-OWNERSHIP",
        detail={"channel": "wholesale", "shortfall_qty": 7},
        **common,
    )

    sales = dashboards.render_briefing("sales", conn, sim_date)
    marketing = dashboards.render_briefing("marketing", conn, sim_date)

    assert "WHOLESALE-CHANNEL-OWNERSHIP" in sales
    assert "DTC-CHANNEL-OWNERSHIP" not in sales
    assert "inventory_shortfall | 1" in marketing
    conn.close()


def test_warehouse_queue_shows_order_promise_before_a_shipment_exists(tmp_path):
    conn = build_world(tmp_path, "warehouse-planned-ship.duckdb")
    promised = START_DATE + timedelta(days=5)
    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, qty_shipped, "
        " unit_price, order_date, requested_ship_date, status) "
        "VALUES ('WO-PLANNED-SHIP', ?, 'ACC-001', 'SKU-0101', 8, 0, 20, ?, ?, 'open')",
        [START_DATE, START_DATE, promised],
    )
    conn.execute(
        "INSERT INTO ops.order_allocations "
        "(allocation_id, sim_date, channel, order_id, order_line_id, sku, "
        " location_id, qty, status, reserved_date, priority_rank) "
        "VALUES ('ALLOC-PLANNED-SHIP', ?, 'wholesale', 'WO-PLANNED-SHIP', "
        "        'LINE-PLANNED-SHIP', 'SKU-0101', 'MAIN', 8, 'reserved', ?, 1)",
        [START_DATE, START_DATE],
    )

    warehouse = dashboards.render_briefing(
        "warehouse", conn, START_DATE + timedelta(days=1)
    )

    queue_row = next(
        line for line in warehouse.splitlines() if "ALLOC-PLANNED-SHIP" in line
    )
    assert str(promised) in queue_row
    conn.close()


def test_procurement_outcomes_close_the_supply_and_finance_decision_loop(tmp_path):
    conn = build_world(tmp_path, "erp-feedback.duckdb")
    outcome_date = START_DATE + timedelta(days=1)
    briefing_date = START_DATE + timedelta(days=7)

    record_event(
        conn,
        event_id="EVT-P2P-FEEDBACK-REQUEST",
        sim_date=outcome_date,
        workflow="procure_to_pay",
        event_type="purchase_request_denied",
        actor_type="agent",
        actor_id="finance",
        causation_type="command",
        causation_id="CMD-P2P-DENY",
        correlation_id="POR-FEEDBACK",
        document_type="purchase_request",
        document_id="POR-FEEDBACK",
        from_status="pending",
        to_status="denied",
        outcome="rejected",
        reason_code="insufficient_liquidity",
    )
    record_event(
        conn,
        event_id="EVT-P2P-FEEDBACK-LIQUIDATION",
        sim_date=outcome_date,
        workflow="procure_to_pay",
        event_type="inventory_liquidation",
        actor_type="agent",
        actor_id="supply_chain",
        causation_type="agent_decision",
        causation_id="EVT-P2P-FEEDBACK-LIQUIDATION",
        correlation_id="DEC-P2P-FEEDBACK",
        document_type="inventory_disposition",
        document_id="LIQ-P2P-FEEDBACK",
        to_status="partially_applied",
        outcome="accepted",
        reason_code="operational_reserve_protected",
        detail={
            "sku": "SKU-0101",
            "approved_qty": 1000,
            "qty": 250,
            "reserve_qty": 750,
        },
    )
    for ordinal in range(15):
        record_event(
            conn,
            event_id=f"EVT-P2P-RECEIPT-NOISE-{ordinal:02d}",
            sim_date=outcome_date + timedelta(days=1),
            workflow="procure_to_pay",
            event_type="goods_received",
            actor_type="system",
            actor_id="warehouse",
            causation_type="physical_event",
            causation_id=f"RECEIPT-NOISE-{ordinal:02d}",
            correlation_id=f"RECEIPT-NOISE-{ordinal:02d}",
            document_type="receipt",
            document_id=f"RECEIPT-NOISE-{ordinal:02d}",
            to_status="received",
            outcome="accepted",
            reason_code="applied",
        )
    record_event(
        conn,
        event_id="EVT-P2P-FEEDBACK-PAYMENT",
        sim_date=outcome_date,
        workflow="procure_to_pay",
        event_type="supplier_bill_payment_rejected",
        actor_type="system",
        actor_id="finance",
        causation_type="schedule",
        causation_id="BILL-DUE-FEEDBACK",
        correlation_id="BILL-FEEDBACK",
        document_type="supplier_bill",
        document_id="BILL-FEEDBACK",
        outcome="rejected",
        reason_code="insufficient_liquidity",
    )

    supply = dashboards.render_briefing(
        "supply_chain", conn, briefing_date, settings=settings()
    )
    finance = dashboards.render_briefing(
        "finance", conn, briefing_date, settings=settings()
    )
    conn.close()

    assert "Recent procurement outcomes" in supply
    assert "POR-FEEDBACK" in supply
    assert "insufficient_liquidity" in supply
    assert "Outcomes from your prior executable controls" in supply
    assert "LIQ-P2P-FEEDBACK" in supply
    assert "operational_reserve_protected" in supply
    assert "requested 1,000, applied 250, protected reserve 750" in supply
    assert "Recent procurement outcomes" in finance
    assert "BILL-FEEDBACK" in finance
    assert "insufficient_liquidity" in finance


def test_briefing_renders_before_any_history_exists(tmp_path):
    """Day one has no snapshots, no P&L and no memos. Nothing may explode."""
    conn = build_world(tmp_path, "empty.duckdb")
    for role in dashboards.ROLES:
        assert dashboards.render_briefing(role, conn, START_DATE).strip()
    conn.close()


def test_every_role_has_a_persona():
    for role in dashboards.ROLES:
        prompt = personas.persona_for(role)
        assert "rationale" in prompt and "memo_summary" in prompt
    with pytest.raises(KeyError):
        personas.persona_for("janitor")


def test_growth_personas_act_on_pipeline_constraints():
    ceo = personas.persona_for("ceo")
    sales = personas.persona_for("sales")

    assert "new-account cadences were suppressed" in ceo
    assert "request one head even if average utilization looks low" in ceo
    assert "ERP-provided door cap" in sales
    assert "buyer's door hint is context, not a ceiling" in sales


def test_json_parser_rejects_oversized_integer_with_actionable_error():
    oversized = "9" * (base.MAX_JSON_INTEGER_DIGITS + 1)

    with pytest.raises(
        ValueError,
        match=rf"integer literal has {len(oversized)} digits;.*at most "
        rf"{base.MAX_JSON_INTEGER_DIGITS} digits",
    ):
        base.extract_json_object(f'{{"inventory_otb": {oversized}}}')


def test_finance_schema_requires_exact_headcount_requisition_ids():
    schema = json_schema_for(FinancePlan)["properties"]

    assert "Exact req_id values" in schema["approved_req_ids"]["description"]
    assert "not an executable wildcard" in schema["denied_req_ids"]["description"]


def test_sales_provider_schema_exposes_volume_but_not_contract_authority():
    commitment_schema = json_schema_for(SalesPlan)["$defs"]["AccountCommitment"]

    assert set(commitment_schema["properties"]) == {
        "account_id",
        "sku",
        "committed_units",
    }
    legacy = AccountCommitment(
        account_id="ACC-001",
        sku="SKU-0101",
        committed_units=1_000,
        committed_price=100.0,
        fill_rate_promise=0.999,
    )
    assert legacy.model_dump(mode="json")["committed_price"] == 100.0
    assert legacy.model_dump(mode="json")["fill_rate_promise"] == 0.999


def test_ceo_provider_schema_exposes_only_bounded_capex_authority():
    schema = json_schema_for(CEODecision)

    assert "capex_authorizations" in schema["properties"]
    assert "capex_approvals" not in schema["properties"]
    authorization = schema["$defs"]["CapexAuthorization"]["properties"]
    assert set(authorization) == {"quote_id", "proposal_id", "max_amount"}
    legacy = CEODecision(
        quarterly_goal="Protect liquidity.",
        capex_approvals=["Old proposal name"],
        cx_refund_leniency=0.5,
        rationale="Replay an old payload without executing it.",
        memo_summary="Legacy authority must be rejected visibly.",
    )
    assert legacy.model_dump(mode="json")["capex_approvals"] == [
        "Old proposal name"
    ]


def test_ceo_backoffice_dispositions_are_department_exact_and_unambiguous():
    base = {
        "quarterly_goal": "Protect service.",
        "cx_refund_leniency": 0.5,
        "rationale": "Use one coherent typed response per department.",
        "memo_summary": "Finance remains constrained.",
    }
    disposition = {
        "category": "backoffice_overload",
        "subject": "DEPT-FINANCE",
        "disposition": "accepted_failure",
        "explanation": "No funded remediation remains.",
    }

    with pytest.raises(ValueError, match="duplicate department subjects"):
        CEODecision.model_validate(
            {
                **base,
                "exception_dispositions": [disposition, disposition],
            }
        )

    with pytest.raises(
        ValueError,
        match="both headcount_requests and exception_dispositions",
    ):
        CEODecision.model_validate(
            {
                **base,
                "headcount_requests": [
                    {
                        "department_id": "DEPT-FINANCE",
                        "role_title": "AP Specialist",
                        "headcount": 1,
                        "salary": 80_000,
                        "justification": "Binding settlement workload.",
                    }
                ],
                "exception_dispositions": [disposition],
            }
        )


@pytest.mark.parametrize(
    ("rationale", "required_field"),
    [
        (
            "I am denying the growth-focused marketing and sales hires.",
            "denied_req_ids",
        ),
        (
            "I am approving the Inventory Planner role.",
            "approved_req_ids",
        ),
        (
            "I am approving the Inventory Planner "
            "(REQ-20260601-CEO-02-00) to meet the covenant.",
            "approved_req_ids",
        ),
        (
            "The growth marketing role and second sales role are denied.",
            "denied_req_ids",
        ),
    ],
)
def test_finance_plural_hires_and_role_titles_report_missing_typed_ids(
    rationale, required_field
):
    plan = FinancePlan.model_validate(
        {
            "inventory_otb": None,
            "approved_po_ids": [],
            "denied_po_ids": [],
            "approved_req_ids": [],
            "denied_req_ids": [],
            "loan_request": None,
            "cash_notes": "",
            "rationale": rationale,
            "memo_summary": "",
        }
    )

    [mismatch] = plan.prose_action_mismatches()
    assert mismatch.fields == (required_field,)


def test_supply_liquidation_mismatch_explains_both_executable_resolutions():
    plan = SupplyPlan.model_validate(
        {
            "purchase_orders": [],
            "reorder_point_updates": [],
            "liquidation_proposals": [],
            "cancel_purchase_order_ids": [],
            "expedite_skus": [],
            "expedite_purchase_order_ids": [],
            "exception_dispositions": [],
            "rationale": "I am liquidating dead inventory this cadence.",
            "memo_summary": "Liquidation is underway.",
        }
    )

    [mismatch] = plan.prose_action_mismatches()
    remediation = mismatch.remediation or ""
    assert "one liquidation_proposals item per affected SKU" in remediation
    assert "dead_inventory exception_dispositions item" in remediation


def test_a_prose_action_mismatch_is_logged_and_still_reaches_the_audit(tmp_path):
    """Recording the plan is what makes the mismatch observable twice over."""
    conn = build_world(tmp_path, "prose-mismatch-telemetry.duckdb")
    plan = MarketingPlan.model_validate(
        {
            **canned_marketing_plan(),
            "promos": [],
            "rationale": "I am implementing a 15% sitewide promotion now.",
        }
    )
    _record_decision(conn, START_DATE, "marketing", plan, None)

    message, detail = conn.execute(
        "SELECT message, detail FROM sim.run_log WHERE level = 'WARN' "
        "AND component = 'agents.prose_contract.marketing'",
    ).fetchone()
    assert "prose commits to promotion" in message
    recorded = json.loads(detail)
    assert recorded["decision_id"] == f"DEC-{START_DATE:%Y%m%d}-marketing"
    assert recorded["fields"] == ["promos"]

    [mismatch] = find_memo_mismatches(conn, START_DATE, START_DATE)
    assert mismatch.promised_action == "promotion"
    assert mismatch.required_field == "promos"
    conn.close()


def test_explicit_supply_declines_do_not_require_phantom_typed_actions():
    plan = SupplyPlan.model_validate(
        {
            "purchase_orders": [],
            "reorder_point_updates": [],
            "liquidation_proposals": [],
            "cancel_purchase_order_ids": [],
            "exception_dispositions": [],
            "rationale": (
                "I am also declining liquidation this cadence. I am not "
                "cancelling any PO, and I am holding rather than requesting "
                "new air freight."
            ),
            "memo_summary": (
                "Liquidation, cancellation, and new expedites are deferred."
            ),
        }
    )

    assert plan.liquidation_proposals == []
    assert plan.cancel_purchase_order_ids == []
    assert plan.air_freight_purchase_orders == ()


@pytest.mark.parametrize(
    ("field", "claim"),
    [
        (
            "rationale",
            "I have moved the six stockouts to explicit backorder treatment.",
        ),
        (
            "memo_summary",
            "We are reserving the next receipt for the affected customer queue.",
        ),
        (
            "explanation",
            "Change allocation treatment for SKU-0403 to an explicit "
            "backorder and next-receipt queue.",
        ),
        (
            "explanation",
            "Reserve the first available receipt for SKU-0203 demand.",
        ),
    ],
)
def test_supply_queue_state_promises_are_reported_without_a_typed_handler(
    field, claim
):
    payload = {
        "purchase_orders": [],
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "cancel_purchase_order_ids": [],
        "expedite_skus": [],
        "expedite_purchase_order_ids": [],
        "exception_dispositions": [
            {
                "category": "unfilled_demand",
                "subject": "SKU-0403",
                "disposition": "adapted",
                "explanation": "Use existing inbound instead of another buy.",
            }
        ],
        "rationale": "No physical supply action is appropriate.",
        "memo_summary": "The shortage remains visible.",
    }
    if field == "explanation":
        payload["exception_dispositions"][0]["explanation"] = claim
    else:
        payload[field] = claim

    [mismatch] = SupplyPlan.model_validate(payload).prose_action_mismatches()
    assert mismatch.action == "queue state change"
    assert "same-plan executable action" in (
        f"{mismatch.message} {mismatch.remediation}"
    )


def test_supply_queue_state_validator_preserves_noncommittal_and_escalated_prose():
    plan = SupplyPlan.model_validate(
        {
            "purchase_orders": [],
            "reorder_point_updates": [],
            "liquidation_proposals": [],
            "cancel_purchase_order_ids": [],
            "expedite_skus": [],
            "expedite_purchase_order_ids": [],
            "exception_dispositions": [
                {
                    "category": "unfilled_demand",
                    "subject": "SKU-0403",
                    "disposition": "escalated",
                    "explanation": (
                        "Escalate to the allocation owner to place demand in "
                        "an explicit backorder or approved-substitute queue."
                    ),
                },
                {
                    "category": "stockout",
                    "subject": "SKU-0203",
                    "disposition": "adapted",
                    "explanation": (
                        "Use the existing inbound rather than request a "
                        "duplicate purchase."
                    ),
                },
            ],
            "rationale": (
                "I am not moving demand into a backorder queue. I am "
                "escalating the unresolved demand to its allocation owner."
            ),
            "memo_summary": (
                "Reservation changes are deferred pending owner action."
            ),
        }
    )

    assert [item.disposition for item in plan.exception_dispositions] == [
        "escalated",
        "adapted",
    ]
    assert plan.prose_action_mismatches() == []


@pytest.mark.parametrize(
    "prose",
    [
        (
            "We will wait rather than approve a new manager role this month. "
            "I will hire an inventory planner now."
        ),
        (
            "We are deferring the new manager role this month. "
            "We are opening an inventory planner requisition now."
        ),
        (
            "I am not requesting the manager role. "
            "I am hiring an inventory planner now."
        ),
    ],
)
def test_later_headcount_promise_is_not_hidden_by_earlier_deferral(prose):
    decision = CEODecision.model_validate(
        {
            "quarterly_goal": "Protect service.",
            "headcount_requests": [],
            "cx_refund_leniency": 0.5,
            "rationale": prose,
            "memo_summary": "",
        }
    )

    [mismatch] = decision.prose_action_mismatches()
    assert mismatch.fields == ("headcount_requests",)
    message = mismatch.message.casefold()
    assert "matched prose:" in message
    assert "manager role" not in message


def test_headcount_deferrals_pass_and_typed_later_promise_is_covered():
    deferral = (
        "We will wait rather than approve a new manager role this month. "
        "No new requisition is authorized."
    )
    deferred = CEODecision(
        quarterly_goal="Protect service.",
        cx_refund_leniency=0.5,
        rationale=deferral,
        memo_summary="Headcount is deferred.",
    )
    assert deferred.headcount_requests == []

    covered = CEODecision(
        quarterly_goal="Protect service.",
        headcount_requests=[
            {
                "department_id": "DEPT-WAREHOUSE",
                "role_title": "Inventory Planner",
                "headcount": 1,
                "salary": 95_000,
                "justification": "Recover inventory control.",
            }
        ],
        cx_refund_leniency=0.5,
        rationale=(
            f"{deferral} I will hire an inventory planner now."
        ),
        memo_summary="Open the typed inventory-planner requisition.",
    )
    assert covered.headcount_requests[0].role_title == "Inventory Planner"


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (
            CEODecision,
            {
                "quarterly_goal": "Protect service.",
                "budget_envelopes": {},
                "launch_approvals": [],
                "launch_rejections": [],
                "capex_approvals": [],
                "facility_action": "none",
                "facility_action_pallets": 0,
                "headcount_requests": [],
                "cx_refund_leniency": 0.5,
                "rationale": "I am opening no new requisitions this cadence.",
                "memo_summary": "No staffing change is approved.",
            },
        ),
        (
            SupplyPlan,
            {
                "purchase_orders": [],
                "reorder_point_updates": [],
                "liquidation_proposals": [],
                "cancel_purchase_order_ids": [],
                "expedite_skus": [],
                "expedite_purchase_order_ids": [],
                "exception_dispositions": [],
                "rationale": (
                    "I am preserving approved demand rather than liquidating "
                    "the flagged inventory."
                ),
                "memo_summary": "Liquidation is deferred.",
            },
        ),
        (
            FinancePlan,
            {
                "inventory_otb": None,
                "approved_po_ids": [],
                "denied_po_ids": [],
                "approved_req_ids": [],
                "denied_req_ids": [],
                "loan_request": None,
                "cash_notes": "Liquidity is adequate.",
                "rationale": (
                    "I am accepting availability risk over paying for an "
                    "unproven expedite. No new loan is requested."
                ),
                "memo_summary": "No financing action is needed.",
            },
        ),
    ],
)
def test_negative_action_prose_does_not_require_typed_action(model, payload):
    model.model_validate(payload)


def test_live_finance_expedite_denial_uses_exact_denied_purchase_request():
    plan = FinancePlan.model_validate(
        {
            "inventory_otb": 350_000.0,
            "approved_po_ids": [],
            "denied_po_ids": ["POR-20260504-002"],
            "approved_req_ids": [],
            "denied_req_ids": [],
            "loan_request": None,
            "cash_notes": (
                "No headcount requisitions are pending. Cash is currently "
                "adequate, but the forecast must distinguish operating cash "
                "generation from inventory liquidation proceeds before the "
                "OTB is increased or debt is drawn."
            ),
            "rationale": (
                "I am reducing May landed-cost open-to-buy to $350,000 because "
                "the reported trailing 28-day EBITDA is negative $2.52 million "
                "and the recent positive cash movement is materially supported "
                "by $956,901 of inventory liquidation proceeds, not operating "
                "profitability. After $179,280 already committed, this leaves "
                "$170,720 for new buys; I am deliberately carrying peak-season "
                "stockout risk rather than fund additional inventory while unit "
                "economics are this weak. I am denying POR-20260504-002: it is "
                "an air-expedite exception, and no demand, stockout, or margin "
                "evidence was provided to justify paying the premium. I am "
                "deferring a new loan request because cash is $4.06 million, "
                "the revolver is undrawn with $5 million headroom, and near-term "
                "AP due is only $41,056; I will revisit financing after a "
                "credible cash forecast and operating-loss diagnosis."
            ),
            "memo_summary": (
                "I am resetting May landed-cost open-to-buy to $350,000, "
                "leaving $170,720 after the $179,280 already committed. I am "
                "denying POR-20260504-002 because the air-expedite premium is "
                "not justified by the information available. I am deferring "
                "new borrowing this cadence while we preserve liquidity and "
                "address the operating loss."
            ),
        }
    )

    assert plan.denied_po_ids == ["POR-20260504-002"]


@pytest.mark.parametrize(
    ("payload", "required_field"),
    [
        (
            {
                "approved_po_ids": [],
                "denied_po_ids": ["POR-20260504-009"],
                "rationale": "I am expediting POR-20260504-009 by air now.",
            },
            "approved_po_ids",
        ),
        (
            {
                "approved_po_ids": [],
                "denied_po_ids": ["POR-20260504-010"],
                "rationale": (
                    "I am denying POR-20260504-009 because it is an "
                    "air-expedite exception."
                ),
            },
            "denied_po_ids",
        ),
    ],
)
def test_finance_expedite_prose_reports_a_missing_typed_ruling(
    payload, required_field
):
    base = {
        "inventory_otb": None,
        "approved_req_ids": [],
        "denied_req_ids": [],
        "loan_request": None,
        "cash_notes": "",
        "memo_summary": "",
    }
    plan = FinancePlan.model_validate({**base, **payload})

    [mismatch] = plan.prose_action_mismatches()
    assert mismatch.fields == (required_field,)


def test_supply_expedite_promise_is_not_covered_by_unrelated_purchase_order():
    payload = {
        "purchase_orders": [
            {
                "sku": "SKU-0101",
                "qty": 2000,
                "supplier_id": "SUP-001",
                "freight": "ocean",
                "needed_by": None,
            }
        ],
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "cancel_purchase_order_ids": [],
        "expedite_skus": [],
        "expedite_purchase_order_ids": [],
        "exception_dispositions": [],
        "rationale": "I am expediting PO-EXISTING-009 by air now.",
        "memo_summary": "",
    }
    [mismatch] = SupplyPlan.model_validate(payload).prose_action_mismatches()
    assert mismatch.action == "expedite"


def test_supply_plan_expedites_existing_inbound_by_exact_po_id():
    plan = SupplyPlan.model_validate(
        {
            "purchase_orders": [],
            "reorder_point_updates": [],
            "liquidation_proposals": [],
            "cancel_purchase_order_ids": [],
            "exception_dispositions": [],
            "expedite_purchase_order_ids": ["PO-EXISTING-1"],
            "rationale": "I am expediting PO-EXISTING-1 by air now.",
            "memo_summary": "The existing inbound flies.",
        }
    )

    assert plan.expedite_purchase_order_ids == ["PO-EXISTING-1"]
    assert plan.air_freight_purchase_orders == ()


def test_generation_schemas_drop_fields_the_erp_now_derives():
    supply = SupplyPlan.model_json_schema()
    assert "expedite_skus" not in supply["properties"]
    assert "freight" in supply["$defs"]["PlannedPO"]["properties"]

    schema = SalesPlan.model_json_schema()
    forecast = schema["$defs"]["ChannelForecast"]
    assert "forecast_revenue" not in forecast["properties"]
    # The single-month shape gave way to a four-quarter horizon, so the units
    # travel on each month's point rather than on the channel.
    assert "forecast_month" not in forecast["properties"]
    assert "monthly_units" in forecast["properties"]
    assert "forecast_units" in schema["$defs"]["MonthlyForecastPoint"]["properties"]

    # Old payloads still carry both, and the ERP recomputes the revenue.
    legacy = SalesPlan.model_validate(
        {
            "channel_forecasts": [
                {
                    "channel": "wholesale",
                    "forecast_month": "2026-04-01",
                    "forecast_units": 1_000,
                    "forecast_revenue": 880_000.0,
                }
            ],
            "rationale": "",
            "memo_summary": "",
        }
    )
    assert legacy.channel_forecasts[0].forecast_units == 1_000


def test_a_new_buy_is_expedited_only_through_its_own_freight_mode():
    base = {
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "cancel_purchase_order_ids": [],
        "expedite_purchase_order_ids": [],
        "exception_dispositions": [],
        "rationale": "I am expediting SKU-0101 by air to cover the stockout.",
        "memo_summary": "The recovery buy flies.",
    }
    purchase = {
        "sku": "SKU-0101",
        "qty": 2000,
        "supplier_id": "SUP-001",
        "needed_by": None,
    }

    plan = SupplyPlan.model_validate(
        {**base, "purchase_orders": [{**purchase, "freight": "air"}]}
    )

    assert plan.air_freight_purchase_orders == ("SKU-0101",)

    # A pre-migration payload carried the same intent beside the buy.
    legacy = SupplyPlan.model_validate(
        {
            **base,
            "purchase_orders": [{**purchase, "freight": "ocean"}],
            "expedite_skus": ["SKU-0101"],
        }
    )

    assert legacy.purchase_orders[0].freight == "air"
    assert legacy.air_freight_purchase_orders == ("SKU-0101",)


# ================================================================ the runner


# ================================================================ wire schema


def _walk_schema(node, path="$"):
    """Every (path, key) pair in a schema, at any depth."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield f"{path}.{key}", key
            yield from _walk_schema(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _walk_schema(value, f"{path}[{i}]")


# One decision model per shape that matters, plus the DM turn and both halves of
# the genesis profile. Between them these cover nested $defs, discriminated
# unions, enums, date fields and open-ended dict fields.
SCHEMA_MODELS = [
    MarketingPlan, SupplyPlan, CEODecision, FinancePlan, ProductPlan,
    DMWeeklyTurn, BrandPortfolio, CommercialPlan,
]


# Everything the provider rejects, in one set: the constraint keywords Pydantic
# emits for `Field(ge=...)`, plus the composition constructs it emits for
# discriminated unions and the rest. Both classes 400 the request, so both
# belong in the same guard — the first live bug slipped through a test that
# only checked constraints.
FORBIDDEN_ON_THE_WIRE = (
    base.UNSUPPORTED_SCHEMA_KEYWORDS | base._STRIPPED_STRUCTURAL_KEYS | {"oneOf"}
)


@pytest.mark.parametrize("model", SCHEMA_MODELS, ids=lambda m: m.__name__)
def test_wire_schema_has_no_unsupported_keywords(model):
    """Anthropic 400s on a schema that so much as mentions `minimum` or `oneOf`,
    at any nesting depth. Pydantic emits both without being asked."""
    schema = json_schema_for(model)
    offenders = [
        path for path, key in _walk_schema(schema) if key in FORBIDDEN_ON_THE_WIRE
    ]
    assert offenders == [], f"{model.__name__} would be rejected at: {offenders}"


def test_every_response_model_in_the_codebase_is_wire_safe():
    """The parametrized list above is hand-maintained, so it can fall behind.
    This sweeps every Pydantic model in the two schema modules — a new
    discriminated union anywhere fails here even if nobody adds it to the list."""
    import inspect

    from pydantic import BaseModel

    from agentic_company import genesis
    from agentic_company.agents import schemas

    offenders: dict[str, list[str]] = {}
    for module in (schemas, genesis):
        for name, obj in vars(module).items():
            if not (inspect.isclass(obj) and issubclass(obj, BaseModel)):
                continue
            if obj is BaseModel:
                continue
            bad = [
                path
                for path, key in _walk_schema(json_schema_for(obj))
                if key in FORBIDDEN_ON_THE_WIRE
            ]
            if bad:
                offenders[f"{module.__name__}.{name}"] = bad
    assert offenders == {}, f"unsupported constructs would reach the wire: {offenders}"


def test_discriminated_union_becomes_anyof_without_losing_branches():
    """The bug that killed all 18 DM turns: Pydantic emits `oneOf` plus a
    `discriminator` for `DMEvent`, and the provider rejects both."""
    raw = DMWeeklyTurn.model_json_schema()["properties"]["events"]["items"]
    assert "oneOf" in raw and "discriminator" in raw, "the fixture stopped reproducing"

    clean = json_schema_for(DMWeeklyTurn)["properties"]["events"]["items"]
    assert "oneOf" not in clean and "discriminator" not in clean
    assert [branch["$ref"] for branch in clean["anyOf"]] == [
        branch["$ref"] for branch in raw["oneOf"]
    ], "every union branch must survive the rewrite, in order"

    # What makes the rewrite exact rather than lossy: each branch pins its tag
    # with a `const`, so at most one can ever match and anyOf == oneOf.
    defs = json_schema_for(DMWeeklyTurn)["$defs"]
    tags = [
        defs[branch["$ref"].rsplit("/", 1)[-1]]["properties"]["event_type"]["const"]
        for branch in clean["anyOf"]
    ]
    assert len(tags) == len(set(tags)), f"union branches are not mutually exclusive: {tags}"


def test_oneof_merges_into_an_existing_anyof():
    merged = base.sanitize_json_schema(
        {"anyOf": [{"type": "null"}], "oneOf": [{"type": "string"}, {"type": "integer"}]}
    )
    assert "oneOf" not in merged
    assert merged["anyOf"] == [{"type": "null"}, {"type": "string"}, {"type": "integer"}]


def test_unsupported_composition_keywords_are_dropped():
    """Defensive: no model emits these today, but a future field might."""
    clean = base.sanitize_json_schema(
        {
            "type": "object",
            "properties": {
                "a": {"type": "string", "not": {"const": "banned"}},
                "b": {"type": "array", "contains": {"type": "integer"}},
                "c": {"type": "object", "propertyNames": {"pattern": "^x"}},
            },
            "if": {"required": ["a"]},
            "then": {"required": ["b"]},
            "dependentRequired": {"a": ["b"]},
        }
    )
    assert set(clean) == {"type", "properties"}
    assert clean["properties"]["a"] == {"type": "string"}
    assert clean["properties"]["b"] == {"type": "array"}
    assert clean["properties"]["c"] == {"type": "object"}


@pytest.mark.parametrize("model", SCHEMA_MODELS, ids=lambda m: m.__name__)
def test_sanitizing_preserves_the_load_bearing_keywords(model):
    """`additionalProperties: false`, `required`, `enum`, `const` and `$ref` are
    supported and carry meaning — stripping them would be its own bug."""
    raw = model.model_json_schema()
    clean = json_schema_for(model)

    def count(schema, wanted):
        return sum(1 for _path, key in _walk_schema(schema) if key == wanted)

    for keyword in ("additionalProperties", "required", "enum", "const", "$ref", "type"):
        assert count(clean, keyword) == count(raw, keyword), (
            f"{model.__name__} lost {keyword!r} during sanitizing"
        )


def test_stripped_bounds_are_restated_in_the_description():
    """The bound has to survive somewhere the model can read, or it emits an
    out-of-range value and burns a retry proving Pydantic works."""
    schema = json_schema_for(MarketingPlan)
    discount = schema["$defs"]["Promo"]["properties"]["discount_pct"]
    assert "minimum" not in discount and "maximum" not in discount
    assert "between 0 and 0.6" in discount["description"]

    leniency = json_schema_for(CEODecision)["properties"]["cx_refund_leniency"]
    assert "between 0 and 1" in leniency["description"]


def test_sanitizer_renders_each_constraint_family():
    raw = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 2, "maximum": 9},
            "floor": {"type": "number", "minimum": 5.0},
            "name": {"type": "string", "minLength": 1, "maxLength": 8},
            "code": {"type": "string", "pattern": "^[A-Z]+$"},
            "tags": {"type": "array", "maxItems": 3, "uniqueItems": True},
            "step": {"type": "number", "multipleOf": 0.5, "exclusiveMinimum": 0},
            "kept": {"type": "string", "description": "Existing prose."},
        },
    }
    clean = base.sanitize_json_schema(raw)
    described = {k: v.get("description", "") for k, v in clean["properties"].items()}

    assert described["count"] == "(must be between 2 and 9)"
    assert described["floor"] == "(must be at least 5)"
    assert described["name"] == "(must be 1 to 8 characters long)"
    assert "^[A-Z]+$" in described["code"]
    assert described["tags"] == "(must be a list of at most 3 items, free of duplicate items)"
    assert "greater than 0" in described["step"] and "multiple of 0.5" in described["step"]
    # An existing description is kept and appended to, never replaced.
    assert described["kept"] == "Existing prose."

    assert base.sanitize_json_schema(raw) == clean, "sanitizing is not idempotent"


def test_sanitizer_does_not_touch_a_property_named_like_a_keyword():
    """`properties` maps caller-chosen names — a field called `maximum` is data,
    not a constraint."""
    raw = {
        "type": "object",
        "properties": {
            "maximum": {"type": "integer", "maximum": 10},
            "pattern": {"type": "string"},
        },
        "required": ["maximum", "pattern"],
    }
    clean = base.sanitize_json_schema(raw)
    assert set(clean["properties"]) == {"maximum", "pattern"}
    assert "maximum" not in clean["properties"]["maximum"]
    assert clean["required"] == ["maximum", "pattern"]


def test_sanitized_schema_still_round_trips_through_the_runner(tmp_path):
    """The schema on the wire is the sanitized one, and a valid payload against
    it still validates — sanitizing loosened the schema, not the contract."""
    conn = build_world(tmp_path, "wire.duckdb")
    backend = FakeLLM({"MarketingPlan": canned_marketing_plan()})
    runner = AgentRunner(settings(), backend=backend)

    plan = runner.call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )
    assert isinstance(plan, MarketingPlan)

    sent = json.loads(
        conn.execute("SELECT request_json FROM ground_truth.llm_calls").fetchone()[0]
    )
    wire = sent["response_format"]["json_schema"]["schema"]
    assert [k for _p, k in _walk_schema(wire) if k in base.UNSUPPORTED_SCHEMA_KEYWORDS] == []
    # The prompt restates the same schema, so it must be clean there too.
    prompt = sent["messages"][-1]["content"]
    assert '"minimum"' not in prompt and '"maximum"' not in prompt
    assert "must be between 0 and 0.6" in prompt, "bounds should reach the model as prose"
    conn.close()


# ================================================================ the runner


def test_retry_loop_recovers_from_invalid_output(tmp_path):
    conn = build_world(tmp_path, "retry.duckdb")
    backend = FakeLLM({"MarketingPlan": canned_marketing_plan()}, poison={"MarketingPlan"})
    runner = AgentRunner(settings(), backend=backend)

    plan = runner.call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )
    assert isinstance(plan, MarketingPlan)
    assert len(backend.calls) == 2, "the bad answer should have been retried exactly once"

    logged = conn.execute(
        "SELECT error FROM ground_truth.llm_calls ORDER BY created_at"
    ).fetchall()
    assert len(logged) == 2
    assert logged[0][0] is not None, "the failed attempt should be logged with its error"
    assert logged[1][0] is None
    conn.close()


class GrammarRefusingLLM(FakeLLM):
    """A provider that will not compile a decoding grammar for this schema.

    Mirrors Anthropic's real behaviour on `DMWeeklyTurn`: the request is
    rejected outright whenever `response_format` is present, and answered
    normally when it is not.
    """

    def __init__(self, payloads):
        super().__init__(payloads)
        self.with_format = 0
        self.without_format = 0

    def complete(self, *, model, messages, response_format, max_tokens):
        if response_format is not None:
            self.with_format += 1
            raise RuntimeError(
                "Error code: 400 - invalid_request_error: The compiled grammar is "
                "too large, which would cause performance issues. Simplify your "
                "tool schemas or reduce the number of strict tools."
            )
        self.without_format += 1
        return super().complete(
            model=model, messages=messages, response_format=None, max_tokens=max_tokens
        )


CANNED_DM_TURN = {
    "events": [],
    "market_commentary": "A quiet week; nothing scheduled.",
}


def test_runner_falls_back_when_the_schema_cannot_be_compiled(tmp_path):
    """A schema too large to decode against is not a dead end: the schema is
    already in the prompt and Pydantic still enforces it."""
    conn = build_world(tmp_path, "grammar.duckdb")
    backend = GrammarRefusingLLM({"DMWeeklyTurn": CANNED_DM_TURN})
    runner = AgentRunner(settings(), backend=backend)

    turn = runner.call_structured(
        "dm", "weekly_turn", "system", "briefing", DMWeeklyTurn, START_DATE, conn
    )
    assert isinstance(turn, DMWeeklyTurn)
    assert (backend.with_format, backend.without_format) == (1, 1)

    logged = conn.execute(
        "SELECT error FROM ground_truth.llm_calls ORDER BY created_at"
    ).fetchall()
    assert "compiled grammar" in logged[0][0], "the rejection should be recorded"
    assert logged[1][0] is None
    conn.close()


def test_a_rejected_schema_is_only_probed_once(tmp_path):
    """Otherwise every DM turn across a seven-year run burns a wasted 400."""
    conn = build_world(tmp_path, "grammar2.duckdb")
    backend = GrammarRefusingLLM({"DMWeeklyTurn": CANNED_DM_TURN})
    runner = AgentRunner(settings(), backend=backend)

    for _ in range(4):
        runner.call_structured(
            "dm", "weekly_turn", "system", "briefing", DMWeeklyTurn, START_DATE, conn
        )
    assert backend.with_format == 1, "the probe should not repeat"
    assert backend.without_format == 4
    conn.close()


def test_the_fallback_memo_survives_a_new_process(tmp_path):
    """Live pacing runs each tick as its own `sim tick`, so an in-process set
    alone re-probes once per invocation forever. The first live run showed
    exactly that: one wasted 400 per process, not one per run."""
    conn = build_world(tmp_path, "memo.duckdb")
    payloads = {"DMWeeklyTurn": CANNED_DM_TURN}

    first = GrammarRefusingLLM(payloads)
    AgentRunner(settings(), backend=first).call_structured(
        "dm", "weekly_turn", "system", "briefing", DMWeeklyTurn, START_DATE, conn
    )
    assert first.with_format == 1, "the first process should probe once"

    stored = conn.execute(
        "SELECT model, schema_name FROM sim.schema_fallbacks"
    ).fetchall()
    assert stored == [("openai/gpt-5.6-luna", "DMWeeklyTurn")]

    # A brand-new runner is a brand-new process as far as the memo is concerned.
    second = GrammarRefusingLLM(payloads)
    AgentRunner(settings(), backend=second).call_structured(
        "dm", "weekly_turn", "system", "briefing", DMWeeklyTurn, START_DATE, conn
    )
    assert second.with_format == 0, "a later process must not re-probe"
    assert second.without_format == 1


def test_the_memo_tolerates_a_database_without_the_table(tmp_path):
    """An older database predates `sim.schema_fallbacks`; probing is the correct
    degradation, not a crash."""
    conn = build_world(tmp_path, "nomemo.duckdb")
    conn.execute("DROP TABLE sim.schema_fallbacks")
    backend = GrammarRefusingLLM({"DMWeeklyTurn": CANNED_DM_TURN})
    runner = AgentRunner(settings(), backend=backend)

    turn = runner.call_structured(
        "dm", "weekly_turn", "system", "briefing", DMWeeklyTurn, START_DATE, conn
    )
    assert isinstance(turn, DMWeeklyTurn)
    assert (backend.with_format, backend.without_format) == (1, 1)
    conn.close()


def test_the_prompt_demands_the_discriminator_field(tmp_path):
    """On the unconstrained path a live DM turn failed with `Unable to extract
    tag using discriminator` — the model omitted `event_type` because nothing
    forced it. The prompt has to say so itself."""
    conn = build_world(tmp_path, "discrim.duckdb")
    backend = FakeLLM({"DMWeeklyTurn": CANNED_DM_TURN})
    AgentRunner(settings(), backend=backend).call_structured(
        "dm", "weekly_turn", "system", "briefing", DMWeeklyTurn, START_DATE, conn
    )
    sent = json.loads(
        conn.execute("SELECT request_json FROM ground_truth.llm_calls").fetchone()[0]
    )
    prompt = sent["messages"][-1]["content"]
    assert "const" in prompt and "which branch" in prompt
    conn.close()


def test_format_rejection_is_remembered_per_model_and_schema(tmp_path):
    """A limit hit on one schema says nothing about another — or about the same
    schema on a different model."""
    conn = build_world(tmp_path, "grammar3.duckdb")
    runner = AgentRunner(settings(), backend=GrammarRefusingLLM({}))
    runner._format_unsupported.add(("openai/gpt-5.6-luna", "DMWeeklyTurn"))

    assert runner.model_for("marketing") == "openai/gpt-5.6-luna"
    assert ("openai/gpt-5.6-luna", "MarketingPlan") not in runner._format_unsupported
    conn.close()


@pytest.mark.parametrize(
    "message",
    [
        "The compiled grammar is too large, which would cause performance issues.",
        "Schema type 'oneOf' is not supported",
        "output_config.format.schema: For 'number' type, properties maximum are not supported",
        "response_format is not supported by this provider",
    ],
)
def test_provider_schema_complaints_are_recognised(message):
    assert base._looks_like_unsupported_format(RuntimeError(message))


def test_ordinary_failures_do_not_trigger_the_fallback():
    """Dropping `response_format` on a rate limit or an outage would quietly
    degrade every later call for no reason."""
    for message in ("429 rate limit exceeded", "connection reset by peer", "503"):
        assert not base._looks_like_unsupported_format(RuntimeError(message))


def test_transient_rate_limit_retries_with_backoff_and_recovers(tmp_path, monkeypatch):
    conn = build_world(tmp_path, "rate-limit-retry.duckdb")
    valid = canned_marketing_plan()
    sleeps = []
    monkeypatch.setattr(base.time, "sleep", sleeps.append)

    class RateLimitedThenValid:
        def __init__(self):
            self.calls = 0

        def complete(self, *, model, messages, response_format, max_tokens):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("429 rate limit exceeded")
            if self.calls == 2:
                return LLMResponse(
                    content="",
                    model=model,
                    raw={
                        "error": {
                            "message": "temporarily rate-limited upstream",
                            "code": 429,
                        }
                    },
                )
            return LLMResponse(
                content=json.dumps(valid),
                model=model,
                finish_reason="stop",
                output_tokens=400,
            )

    backend = RateLimitedThenValid()
    plan = AgentRunner(settings(), backend=backend).call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )

    assert plan.memo_summary == valid["memo_summary"]
    assert backend.calls == 3
    assert sleeps == [1.0, 2.0]
    errors = conn.execute(
        "SELECT error FROM ground_truth.llm_calls "
        "WHERE error IS NOT NULL ORDER BY created_at"
    ).fetchall()
    assert "429 rate limit exceeded" in errors[0][0]
    assert "temporarily rate-limited upstream" in errors[1][0]
    conn.close()


def test_runner_gives_up_after_max_attempts(tmp_path):
    conn = build_world(tmp_path, "giveup.duckdb")
    backend = FakeLLM({}, poison=set())
    runner = AgentRunner(settings(), backend=backend)

    with pytest.raises(AgentCallError):
        runner.call_structured(
            "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
        )
    attempts = conn.execute("SELECT count(*) FROM ground_truth.llm_calls").fetchone()[0]
    assert attempts == settings().agents.max_attempts
    conn.close()


def test_output_expansion_does_not_consume_validation_attempts(tmp_path):
    conn = build_world(tmp_path, "adaptive-output.duckdb")
    valid = canned_marketing_plan()
    invalid = dict(valid, email_sends_per_week=99)

    class LengthThenValid:
        def __init__(self):
            self.budgets = []
            self.prompts = []

        def complete(self, *, model, messages, response_format, max_tokens):
            self.budgets.append(max_tokens)
            self.prompts.append(messages[-1]["content"])
            if len(self.budgets) == 1:
                return LLMResponse(
                    content=json.dumps(invalid),
                    model=model,
                    finish_reason="stop",
                    output_tokens=400,
                )
            if len(self.budgets) <= 3:
                return LLMResponse(
                    content='{"rationale":"still thinking"',
                    model=model,
                    finish_reason="length",
                    output_tokens=max_tokens,
                )
            return LLMResponse(
                content=json.dumps(valid),
                model=model,
                finish_reason="stop",
                output_tokens=400,
            )

    live_settings = settings()
    live_settings.agents.max_output_tokens = 1000
    live_settings.agents.max_attempts = 2
    backend = LengthThenValid()
    plan = AgentRunner(live_settings, backend=backend).call_structured(
        "marketing",
        "weekly",
        "system",
        "briefing",
        MarketingPlan,
        START_DATE,
        conn,
    )

    assert plan.memo_summary == valid["memo_summary"]
    assert backend.budgets == [1000, 1000, 2000, 4000]
    assert "email_sends_per_week" in backend.prompts[2]
    assert "still mandatory" in backend.prompts[3]
    errors = conn.execute(
        "SELECT error FROM ground_truth.llm_calls "
        "WHERE error IS NOT NULL ORDER BY created_at"
    ).fetchall()
    assert "email_sends_per_week" in errors[0][0]
    assert "finish_reason=length" in errors[1][0]
    assert "output_tokens=1000/1000" in errors[1][0]
    conn.close()


def test_empty_provider_choice_is_treated_as_budget_exhaustion(tmp_path):
    """OpenRouter can omit finish/usage metadata when reasoning consumes the cap."""
    conn = build_world(tmp_path, "empty-provider-choice.duckdb")
    valid = canned_finance_ruling_plan("")

    class EmptyThenValid:
        def __init__(self):
            self.budgets = []

        def complete(self, *, model, messages, response_format, max_tokens):
            self.budgets.append(max_tokens)
            if len(self.budgets) == 1:
                return LLMResponse(
                    content="",
                    model=model,
                    raw={"choices": []},
                )
            return LLMResponse(
                content=json.dumps(valid),
                model=model,
                finish_reason="stop",
                output_tokens=400,
            )

    live_settings = settings()
    live_settings.agents.max_output_tokens = 1000
    live_settings.agents.max_attempts = 1
    backend = EmptyThenValid()

    plan = AgentRunner(live_settings, backend=backend).call_structured(
        "finance",
        "weekly_finance_rulings",
        "system",
        "briefing",
        FinanceRulingPlan,
        START_DATE,
        conn,
    )

    assert plan.memo_summary == valid["memo_summary"]
    assert backend.budgets == [1000, 2000]
    error = conn.execute(
        "SELECT error FROM ground_truth.llm_calls WHERE error IS NOT NULL"
    ).fetchone()[0]
    assert "choices=0" in error
    conn.close()


class _TruncateBelow:
    """Exhausts its budget below `works_at`; returns a valid plan at or above."""

    def __init__(self, works_at: int, payload: dict):
        self.works_at = works_at
        self.payload = payload
        self.budgets: list[int] = []

    def complete(self, *, model, messages, response_format, max_tokens):
        self.budgets.append(max_tokens)
        if max_tokens < self.works_at:
            return LLMResponse(
                content='{"rationale":"still thinking"',
                model=model,
                finish_reason="length",
                output_tokens=max_tokens,
            )
        return LLMResponse(
            content=json.dumps(self.payload),
            model=model,
            finish_reason="stop",
            output_tokens=400,
        )


def test_exhausted_output_budget_is_remembered_for_later_calls(tmp_path):
    conn = build_world(tmp_path, "persistent-output-floor.duckdb")
    valid = canned_marketing_plan()
    live_settings = settings()
    live_settings.agents.max_output_tokens = 1000
    live_settings.agents.max_attempts = 2

    first = _TruncateBelow(4000, valid)
    AgentRunner(live_settings, backend=first).call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )
    assert first.budgets == [1000, 2000, 4000]
    assert conn.execute(
        "SELECT max_output_tokens FROM sim.output_token_floors "
        "WHERE schema_name = 'MarketingPlan'"
    ).fetchone()[0] == 4000

    # A fresh runner is what the next `sim tick` process gets. It must open at
    # the learned floor instead of re-paying the two truncated round trips.
    second = _TruncateBelow(4000, valid)
    AgentRunner(live_settings, backend=second).call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )
    assert second.budgets == [4000]
    conn.close()


def test_learned_output_floor_does_not_lower_a_raised_config_budget(tmp_path):
    conn = build_world(tmp_path, "output-floor-lower-bound.duckdb")
    valid = canned_marketing_plan()
    conn.execute(
        "INSERT INTO sim.output_token_floors "
        "(model, schema_name, max_output_tokens, reason, updated_at) "
        "VALUES (?, 'MarketingPlan', 2000, 'test', now())",
        [Settings().models.for_role("marketing")],
    )
    # Below the learned floor, the floor wins — otherwise this test could pass
    # vacuously on a floor row that was never matched at all.
    low = settings()
    low.agents.max_output_tokens = 1000
    used_floor = _TruncateBelow(0, valid)
    AgentRunner(low, backend=used_floor).call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )
    assert used_floor.budgets == [2000]

    # Above it, the operator's configured budget wins.
    high = settings()
    high.agents.max_output_tokens = 8000
    backend = _TruncateBelow(0, valid)
    AgentRunner(high, backend=backend).call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )
    assert backend.budgets == [8000]
    conn.close()


def test_output_floor_survives_a_database_without_the_table(tmp_path):
    conn = build_world(tmp_path, "output-floor-legacy-db.duckdb")
    conn.execute("DROP TABLE sim.output_token_floors")
    valid = canned_marketing_plan()
    live_settings = settings()
    live_settings.agents.max_output_tokens = 1000
    live_settings.agents.max_attempts = 2

    backend = _TruncateBelow(4000, valid)
    plan = AgentRunner(live_settings, backend=backend).call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )
    assert plan.memo_summary == valid["memo_summary"]
    assert backend.budgets == [1000, 2000, 4000]
    conn.close()


def test_a_repeated_validation_error_restarts_from_authoritative_briefing(tmp_path):
    conn = build_world(tmp_path, "typed-action-restart.duckdb")
    valid = canned_marketing_plan()
    invalid = dict(valid, email_sends_per_week=99)

    class RepeatingThenValid:
        def __init__(self):
            self.calls = []

        def complete(self, *, model, messages, response_format, max_tokens):
            self.calls.append(messages)
            payload = invalid if len(self.calls) <= 2 else valid
            return LLMResponse(
                content=json.dumps(payload),
                model=model,
                finish_reason="stop",
                output_tokens=300,
            )

    backend = RepeatingThenValid()
    plan = AgentRunner(settings(), backend=backend).call_structured(
        "marketing",
        "weekly",
        "system",
        "briefing",
        MarketingPlan,
        START_DATE,
        conn,
    )

    assert plan.memo_summary == valid["memo_summary"]
    assert "are not executable wildcards" in backend.calls[0][-1]["content"]
    assert "copy every affected identifier exactly" in backend.calls[1][-1][
        "content"
    ].lower()
    assert len(backend.calls[2]) == 2
    assert "failed this exact contract repeatedly" in backend.calls[2][-1]["content"]
    conn.close()


def test_out_of_bounds_values_are_rejected_and_fed_back(tmp_path):
    """Providers do not enforce numeric bounds; Pydantic is what does."""
    conn = build_world(tmp_path, "bounds.duckdb")
    bad = dict(canned_marketing_plan(), email_sends_per_week=99)
    responses = iter([bad, canned_marketing_plan()])
    backend = FakeLLM({"MarketingPlan": lambda _c: next(responses)})
    runner = AgentRunner(settings(), backend=backend)

    plan = runner.call_structured(
        "marketing", "weekly", "system", "briefing", MarketingPlan, START_DATE, conn
    )
    assert plan.email_sends_per_week == 2
    error = conn.execute(
        "SELECT error FROM ground_truth.llm_calls WHERE error IS NOT NULL"
    ).fetchone()[0]
    assert "email_sends_per_week" in error
    conn.close()


# ================================================================ orchestration


def test_weekly_agents_record_decisions_memos_and_calls(tmp_path):
    conn = build_world(tmp_path, "weekly.duckdb")
    run_tick(conn, 14, echo_sanity=False)
    monday = START_DATE + timedelta(days=14)

    result = run_weekly_agents(
        conn, settings(), monday, AgentRunner(settings(), backend=FakeLLM(full_payloads()))
    )
    assert result.failed == []
    assert set(result.ran) == {"supply_chain", "marketing", "warehouse", "finance"}

    decisions = dict(
        conn.execute(
            "SELECT agent_role, decision_type FROM ground_truth.decisions WHERE sim_date = ?",
            [monday],
        ).fetchall()
    )
    assert decisions == {
        "supply_chain": "supply_plan",
        "marketing": "marketing_plan",
        "warehouse": "warehouse_plan",
        "finance": "finance_plan",
    }

    memos = conn.execute(
        "SELECT count(*) FROM comms.memos WHERE sim_date = ? AND body <> ''", [monday]
    ).fetchone()[0]
    assert memos == 4

    calls = conn.execute("SELECT count(*) FROM ground_truth.llm_calls").fetchone()[0]
    assert calls == 4

    rationale, memo = conn.execute(
        "SELECT rationale, memo_summary FROM ground_truth.decisions "
        "WHERE sim_date = ? AND agent_role = 'finance'",
        [monday],
    ).fetchone()
    assert rationale and memo and rationale != memo
    conn.close()


def test_the_two_finance_passes_do_not_shadow_each_other(tmp_path):
    """The ruling row used to hide the policy row from every latest-wins read."""
    from agentic_company.agents.department_recording import (
        finance_policy_payloads,
    )

    conn = build_world(tmp_path, "finance-passes.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)

    result = run_weekly_agents(
        conn,
        settings(),
        monday,
        AgentRunner(settings(), backend=FakeLLM(full_payloads())),
        split_finance=True,
    )

    assert result.failed == []
    assert dict(
        conn.execute(
            "SELECT decision_id, decision_type FROM ground_truth.decisions "
            "WHERE sim_date = ? AND agent_role = 'finance'",
            [monday],
        ).fetchall()
    ) == {
        f"DEC-{monday:%Y%m%d}-finance-policy": "finance_policy_plan",
        f"DEC-{monday:%Y%m%d}-finance-rulings": "finance_plan",
    }
    # The policy row is what a standing-envelope read resolves to, even though
    # the ruling row was written later and sorts after it.
    policy = finance_policy_payloads(conn, monday, exact=True)[0]
    budget, source = otb.budget_in_force(conn, settings(), monday)
    assert policy["inventory_otb"] is not None
    assert (budget, source) == (policy["inventory_otb"], "finance")
    conn.close()


def test_a_legacy_one_pass_finance_row_still_sets_the_envelope(tmp_path):
    """Checkpoints written before the cadence split carry both passes on one row."""
    conn = build_world(tmp_path, "legacy-finance.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)
    baseline = otb.inventory_otb_baseline(conn, settings(), monday)

    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'finance', 'finance_plan', ?, '', '')",
        [
            f"DEC-{monday:%Y%m%d}-finance",
            monday,
            json.dumps({"inventory_otb": baseline, "approved_po_ids": []}),
        ],
    )

    assert otb.budget_in_force(conn, settings(), monday) == (baseline, "finance")
    conn.close()


def test_buys_within_budget_clear_without_finance(tmp_path):
    conn = build_world(tmp_path, "supply.duckdb")
    # This is about the routing of an agent's buy, so the agent has to be the one
    # buying. Disable the mechanical policy explicitly in this fixture so the
    # warmup leaves short lines for the planner. A stale/empty supply decision
    # intentionally cannot do that anymore: only an exact-day complete review
    # supersedes the fallback.
    profile = json.loads(
        conn.execute("SELECT company_profile FROM sim.state WHERE id = 1").fetchone()[0]
    )
    profile.setdefault("params", {})["supply.auto_replenish_enabled"] = False
    conn.execute(
        "UPDATE sim.state SET company_profile = ? WHERE id = 1",
        [json.dumps(profile)],
    )
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)

    run_weekly_agents(
        conn, settings(), monday, AgentRunner(settings(), backend=FakeLLM(full_payloads()))
    )
    rows = conn.execute(
        "SELECT request_type, status, decided_by, count(*) FROM ops.po_requests "
        "GROUP BY ALL"
    ).fetchall()
    assert rows, "Supply Chain planned no buys"

    within = [r for r in rows if r[0] == otb.WITHIN_OTB]
    assert within, "nothing cleared against the open-to-buy budget"
    for _type, status, decided_by, _n in within:
        assert status == "approved"
        assert decided_by == "otb_auto", "a within-budget buy should not need Finance"

    # Nothing is left unruled: exceptions were decided by Finance the same week.
    unruled = conn.execute(
        "SELECT count(*) FROM ops.po_requests WHERE status = 'pending'"
    ).fetchone()[0]
    assert unruled == 0

    # Every agent-authored request cites the decision that produced it.
    # Mechanical replenishment cites its policy causation in workflow.events.
    orphans = conn.execute(
        "SELECT count(*) FROM ops.po_requests r "
        "WHERE r.requested_by = 'supply_chain' AND NOT EXISTS "
        "(SELECT 1 FROM ground_truth.decisions d WHERE d.decision_id = r.decision_id)"
    ).fetchone()[0]
    assert orphans == 0
    conn.close()


def test_oversized_buys_become_finance_exceptions(tmp_path):
    """The three gates: over authority, over budget, and an air premium.

    The gate under test is the routing, not the size of the fixture company. A
    planned quantity is bounded by inventory position now —
    :func:`agents.supply_purchasing.clamp_qty` cuts an ask for units the company
    already holds or has on the water — so an ask cannot be inflated past the
    authority limit by asking for two years of cover. The delegated limit is
    lowered here instead, which puts a buy the SKU genuinely needs on the far side
    of it and leaves the routing to prove itself against a legitimate request.
    """
    conn = build_world(tmp_path, "exceptions.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)
    gated = settings()
    gated.purchasing.po_authority_limit = 400_000.0
    _make_skus_short(conn, "SKU-0101", "SKU-0102")

    plan = {
        "purchase_orders": [
            # A whole cover of a short SKU, which lands above the authority limit.
            {"sku": "SKU-0102", "qty": 85_000, "supplier_id": "SUP-001",
             "freight": "ocean", "needed_by": None},
            # Small, but air-freighted: ~$69k of air freight, over the $50k limit.
            {"sku": "SKU-0101", "qty": 20_000, "supplier_id": "SUP-001",
             "freight": "air", "needed_by": None},
            # Comfortably inside every threshold.
            {"sku": "SKU-0303", "qty": 3_000, "supplier_id": "SUP-001",
             "freight": "ocean", "needed_by": None},
        ],
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "expedite_skus": [],
        "rationale": "Testing the gates.",
        "memo_summary": "Three buys.",
    }
    payloads = full_payloads()
    payloads["SupplyPlan"] = plan
    # Finance denies everything so the routing, not the ruling, is what shows.
    payloads["FinancePlan"] = lambda briefing: dict(
        canned_finance_plan(briefing),
        approved_po_ids=[],
        denied_po_ids=_EXCEPTION_ROW.findall(briefing) and
        [m[0] for m in _EXCEPTION_ROW.findall(briefing)],
    )
    run_weekly_agents(
        conn, gated, monday, AgentRunner(gated, backend=FakeLLM(payloads))
    )

    by_sku = {
        sku: (request_type, status, cost)
        for sku, request_type, status, cost in conn.execute(
            "SELECT sku, request_type, status, est_total_cost FROM ops.po_requests "
            "WHERE requested_by = 'supply_chain'"
        ).fetchall()
    }
    assert by_sku["SKU-0102"][:2] == (otb.OVER_AUTHORITY, "denied")
    # For the reason the gate says: the clamp left it above the limit.
    assert float(by_sku["SKU-0102"][2]) > gated.purchasing.po_authority_limit
    assert by_sku["SKU-0101"][:2] == (otb.AIR_EXPEDITE, "denied")
    assert by_sku["SKU-0303"][:2] == (otb.DEMAND_BACKED, "approved")

    # A denied buy never becomes a PO.
    run_tick(conn, 3, echo_sanity=False)
    assert conn.execute(
        "SELECT count(*) FROM ops.purchase_orders WHERE sku IN ('SKU-0101', 'SKU-0102') "
        "AND approved_by = 'finance'"
    ).fetchone()[0] == 0
    conn.close()


def test_budget_exhaustion_pushes_later_buys_into_exceptions(tmp_path):
    conn = build_world(tmp_path, "budget.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)

    tight = Settings()
    tight.purchasing.po_authority_limit = 750_000.0
    # Mechanical replenishment now goes through the same request graph, so its
    # earlier same-month buys are real commitments rather than hidden setup.
    # Finance's standing envelope gives this decision $300k of room above that
    # base — the derived envelope is sized off the cash forecast, so tightening
    # the configured default no longer tightens the month.
    prior_commitments = otb.committed_this_month(conn, monday)
    envelope = prior_commitments + 300_000.0
    _set_standing_otb(conn, monday - timedelta(days=7), envelope)
    _make_skus_short(conn, "SKU-0101", "SKU-0102", "SKU-0103")

    # The two supported portions bypass OTB; the third still carries a
    # speculative tail and clears only because that tail fits the remaining band.
    plan = {
        "purchase_orders": [
            {"sku": sku, "qty": 40_000 if sku == "SKU-0103" else 10_000,
             "supplier_id": "SUP-001",
             "freight": "ocean", "needed_by": None}
            for sku in ("SKU-0101", "SKU-0102", "SKU-0103")
        ],
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "expedite_skus": [],
        "rationale": "Priority order matters.",
        "memo_summary": "Three buys in priority order.",
    }
    payloads = full_payloads()
    payloads["SupplyPlan"] = plan
    payloads["FinancePlan"] = dict(
        canned_finance_plan(""),
        inventory_otb=envelope,
        approved_po_ids=[],
        denied_po_ids=[],
    )
    run_weekly_agents(conn, tight, monday, AgentRunner(tight, backend=FakeLLM(payloads)))

    routed = dict(
        conn.execute(
            "SELECT sku, request_type FROM ops.po_requests WHERE sim_date = ?",
            [monday],
        ).fetchall()
    )
    assert routed["SKU-0101"] == otb.DEMAND_BACKED
    assert routed["SKU-0102"] == otb.DEMAND_BACKED
    assert routed["SKU-0103"] == otb.WITHIN_OTB
    speculative = conn.execute(
        "SELECT est_total_cost - demand_backed_landed "
        "FROM ops.po_requests WHERE sim_date = ? AND sku = 'SKU-0103'",
        [monday],
    ).fetchone()[0]
    assert float(speculative) > 0

    position = otb.position(conn, tight, monday)
    assert position.budget == pytest.approx(envelope)
    incremental_commitment = position.committed - prior_commitments
    assert 0 < incremental_commitment <= 300_000.0
    conn.close()


def _make_skus_short(conn, *skus: str) -> None:
    """Empty a SKU's inventory position so a large ask survives the clamp.

    The position clamp cuts any ask past headroom-to-target, so a routing test
    that needs an oversized buy must first make the SKU genuinely short: no
    stock, nothing on the water, nothing promised.
    """
    conn.execute(
        "UPDATE ops.inventory_snapshots SET on_hand_units = allocated_units, "
        "on_order_units = 0, available_units = 0 "
        "WHERE sku IN (SELECT unnest(?)) AND sim_date = "
        "(SELECT max(sim_date) FROM ops.inventory_snapshots)",
        [list(skus)],
    )


def _set_standing_otb(conn, sim_date: date, amount: float) -> None:
    """Record a Finance policy pass that set the month's envelope."""
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'finance', 'finance_policy_plan', ?, '', '')",
        [
            f"DEC-{sim_date:%Y%m%d}-finance-policy",
            sim_date,
            json.dumps({"inventory_otb": amount}),
        ],
    )


def test_a_marginal_overrun_clears_on_the_tolerance_band(tmp_path):
    """Finance rules on exceptions, not on a buy that missed the budget by 8%."""
    conn = build_world(tmp_path, "band.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)

    tight = Settings()
    tight.purchasing.po_authority_limit = 750_000.0
    prior_commitments = otb.committed_this_month(conn, monday)
    # Two ~$130k buys against $250k of room: the second runs about $10k past the
    # budget, well inside a tenth of it.
    envelope = prior_commitments + 250_000.0
    _set_standing_otb(conn, monday - timedelta(days=7), envelope)
    _make_skus_short(conn, "SKU-0101", "SKU-0102")

    payloads = full_payloads()
    payloads["SupplyPlan"] = {
        "purchase_orders": [
            {"sku": sku, "qty": 10_000, "supplier_id": "SUP-001",
             "freight": "ocean", "needed_by": None}
            for sku in ("SKU-0101", "SKU-0102")
        ],
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "expedite_skus": [],
        "rationale": "Both buys are needed for the same replenishment cycle.",
        "memo_summary": "Two buys, the second marginally over budget.",
    }
    payloads["FinancePlan"] = dict(
        canned_finance_plan(""),
        inventory_otb=envelope,
        approved_po_ids=[],
        denied_po_ids=[],
    )
    run_weekly_agents(conn, tight, monday, AgentRunner(tight, backend=FakeLLM(payloads)))

    requests = conn.execute(
        "SELECT po_request_id, request_type, status, est_total_cost "
        "FROM ops.po_requests WHERE sim_date = ? ORDER BY po_request_id",
        [monday],
    ).fetchall()
    assert [row[1] for row in requests] == [otb.DEMAND_BACKED, otb.DEMAND_BACKED]
    assert [row[2] for row in requests] == ["approved", "approved"]
    # The month is over its envelope and nothing was put in front of Finance.
    assert sum(float(row[3]) for row in requests) + prior_commitments > envelope
    assert conn.execute(
        "SELECT count(*) FROM comms.handoffs WHERE sim_date = ? "
        "AND category = 'purchase_exception'",
        [monday],
    ).fetchone()[0] == 0

    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'open_to_buy_band_clearance'"
    ).fetchone()[0] == 0
    conn.close()


def test_the_tolerance_band_is_a_monthly_allowance_not_a_per_buy_one():
    """Three small overruns cannot each be waved through in turn."""
    limits = Settings()
    candidates = [
        otb.RoutingCandidate(sku=f"SKU-{index}", landed=60_000.0, freight=0.0, mode="ocean")
        for index in range(3)
    ]
    routings = otb.route_batch(
        settings=limits,
        candidates=candidates,
        remaining=100_000.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1), budget=0.0, committed=0.0, source="unset"
        ),
        band_remaining=25_000.0,
    )
    assert [routing.request_type for routing in routings] == [
        otb.WITHIN_OTB,
        otb.WITHIN_OTB,
        otb.OVER_OTB,
    ]
    assert routings[1].band_draw == pytest.approx(20_000.0)


def test_cash_exposure_headroom_routes_routine_buys_to_finance():
    """Advisory OTB cannot bypass an already exhausted cash ceiling."""
    limits = advisory_settings()
    candidates = [
        otb.RoutingCandidate(sku="SKU-A", landed=60.0, freight=0.0, mode="ocean"),
        otb.RoutingCandidate(sku="SKU-B", landed=50.0, freight=0.0, mode="ocean"),
    ]
    routings = otb.route_batch(
        settings=limits,
        candidates=candidates,
        remaining=1_000.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1), budget=0.0, committed=0.0, source="unset"
        ),
        cash_exposure_headroom=100.0,
    )
    assert [routing.request_type for routing in routings] == [
        otb.WITHIN_OTB,
        otb.CASH_EXPOSURE,
    ]
    assert "typed exposure override" in routings[1].reason


def test_ordinary_then_stockout_must_fit_both_exposure_headrooms():
    limits = advisory_settings()
    routings = otb.route_batch(
        settings=limits,
        candidates=[
            otb.RoutingCandidate(
                sku="SKU-ORDINARY",
                landed=60.0,
                freight=0.0,
                mode="ocean",
            ),
            otb.RoutingCandidate(
                sku="SKU-STOCKOUT",
                landed=60.0,
                freight=0.0,
                mode="ocean",
                material_stockout=True,
            ),
        ],
        remaining=1_000.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1),
            budget=0.0,
            committed=0.0,
            source="unset",
        ),
        cash_exposure_headroom=100.0,
        liquidity_exposure_headroom=100.0,
    )

    assert [routing.request_type for routing in routings] == [
        otb.WITHIN_OTB,
        otb.CASH_EXPOSURE,
    ]
    assert "liquidity headroom" in routings[1].reason


def test_demand_backed_candidate_still_requires_full_liquidity_headroom():
    limits = advisory_settings()
    routings = otb.route_batch(
        settings=limits,
        candidates=[
            otb.RoutingCandidate(
                sku="SKU-BACKED",
                landed=200.0,
                freight=0.0,
                mode="ocean",
                demand_backed_landed=200.0,
            )
        ],
        remaining=0.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1),
            budget=0.0,
            committed=0.0,
            source="unset",
        ),
        cash_exposure_headroom=100.0,
        liquidity_exposure_headroom=100.0,
    )

    assert routings[0].request_type == otb.CASH_EXPOSURE
    assert "full landed cost" in routings[0].reason



def test_purchase_exposure_headroom_preserves_existing_revenue_breach(
    monkeypatch,
):
    exposure = otb.PurchaseExposure(
        trailing_28d_net_revenue=100.0,
        monthly_released=0.0,
        forward_balance_obligations=0.0,
        forward_freight_obligations=0.0,
        candidate_landed=0.0,
        aggregate_exposure=100.0,
        revenue_ceiling=99.999,
        liquidity_ceiling=1_000.0,
        ceiling=100.0,
        liquidity_exposure=150.0,
    )
    monkeypatch.setattr(
        otb,
        "current_available_above_buffer",
        lambda *_args, **_kwargs: 1_000.0,
    )
    monkeypatch.setattr(
        otb,
        "purchase_exposure",
        lambda *_args, **_kwargs: exposure,
    )

    assert otb.purchase_exposure_headroom(
        None,
        Settings(),
        date(2026, 3, 1),
        revenue_multiple=12.0,
    ) == pytest.approx(-0.001)


def test_already_breached_revenue_headroom_blocks_fully_backed_candidate():
    limits = advisory_settings()
    routings = otb.route_batch(
        settings=limits,
        candidates=[
            otb.RoutingCandidate(
                sku="SKU-BACKED",
                landed=200.0,
                freight=0.0,
                mode="ocean",
                demand_backed_landed=200.0,
            )
        ],
        remaining=0.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1),
            budget=0.0,
            committed=0.0,
            source="unset",
        ),
        cash_exposure_headroom=-0.001,
        liquidity_exposure_headroom=1_000.0,
    )

    assert routings[0].request_type == otb.CASH_EXPOSURE
    assert "cash-exposure headroom" in routings[0].reason


@pytest.mark.parametrize(
    ("cash_headroom", "liquidity_headroom", "reason_fragment"),
    [
        (199.996, 1_000.0, "cash-exposure headroom"),
        (1_000.0, 199.996, "liquidity headroom"),
    ],
)
def test_subcent_exposure_overage_routes_to_finance(
    cash_headroom,
    liquidity_headroom,
    reason_fragment,
):
    routings = otb.route_batch(
        settings=advisory_settings(),
        candidates=[
            otb.RoutingCandidate(
                sku="SKU-SUBCENT",
                landed=200.0,
                freight=0.0,
                mode="ocean",
            )
        ],
        remaining=1_000.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1),
            budget=0.0,
            committed=0.0,
            source="unset",
        ),
        cash_exposure_headroom=cash_headroom,
        liquidity_exposure_headroom=liquidity_headroom,
    )

    assert routings[0].request_type == otb.CASH_EXPOSURE
    assert reason_fragment in routings[0].reason


def test_purchase_exposure_uses_decimal_for_exact_cent_boundaries():
    revenue = otb.PurchaseExposure(
        trailing_28d_net_revenue=0.0,
        monthly_released=0.0,
        forward_balance_obligations=0.0,
        forward_freight_obligations=0.0,
        candidate_landed=0.07,
        aggregate_exposure=0.04 + 0.07,
        revenue_ceiling=0.11,
        liquidity_ceiling=1_000.0,
        ceiling=0.11,
        candidate_speculative_landed=0.07,
        liquidity_exposure=0.04 + 0.07,
    )
    liquidity = otb.PurchaseExposure(
        trailing_28d_net_revenue=0.0,
        monthly_released=0.0,
        forward_balance_obligations=0.0,
        forward_freight_obligations=0.0,
        candidate_landed=0.07,
        aggregate_exposure=0.0,
        revenue_ceiling=None,
        liquidity_ceiling=0.11,
        ceiling=0.11,
        candidate_demand_backed_landed=0.07,
        liquidity_exposure=0.04 + 0.07,
    )

    assert not revenue.revenue_breached
    assert not revenue.breached
    assert not liquidity.liquidity_breached
    assert not liquidity.breached


@pytest.mark.parametrize("revenue_multiple", [12.0, None])
def test_exact_exposure_headroom_allows_exact_candidate(
    monkeypatch,
    revenue_multiple,
):
    exposure = otb.PurchaseExposure(
        trailing_28d_net_revenue=0.0,
        monthly_released=0.0,
        forward_balance_obligations=0.0,
        forward_freight_obligations=0.0,
        candidate_landed=0.0,
        aggregate_exposure=100.01 if revenue_multiple is not None else 0.0,
        revenue_ceiling=110.0 if revenue_multiple is not None else None,
        liquidity_ceiling=110.0,
        ceiling=110.0,
        liquidity_exposure=100.01,
    )
    monkeypatch.setattr(
        otb,
        "current_available_above_buffer",
        lambda *_args, **_kwargs: 1_000.0,
    )
    monkeypatch.setattr(
        otb,
        "purchase_exposure",
        lambda *_args, **_kwargs: exposure,
    )

    headroom = otb.purchase_exposure_headroom(
        None,
        Settings(),
        date(2026, 3, 1),
        revenue_multiple=revenue_multiple,
    )
    routings = otb.route_batch(
        settings=advisory_settings(),
        candidates=[
            otb.RoutingCandidate(
                sku="SKU-EXACT",
                landed=9.99,
                freight=0.0,
                mode="ocean",
            )
        ],
        remaining=1_000.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1),
            budget=0.0,
            committed=0.0,
            source="unset",
        ),
        cash_exposure_headroom=(
            headroom if revenue_multiple is not None else 1_000.0
        ),
        liquidity_exposure_headroom=(
            1_000.0 if revenue_multiple is not None else headroom
        ),
    )

    assert headroom == pytest.approx(9.99)
    assert routings[0].request_type == otb.WITHIN_OTB


def test_exposure_headroom_decrements_cent_batches_exactly():
    routings = otb.route_batch(
        settings=advisory_settings(),
        candidates=[
            otb.RoutingCandidate(sku="SKU-A", landed=0.04, freight=0.0, mode="ocean"),
            otb.RoutingCandidate(sku="SKU-B", landed=0.07, freight=0.0, mode="ocean"),
        ],
        remaining=1_000.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1),
            budget=0.0,
            committed=0.0,
            source="unset",
        ),
        cash_exposure_headroom=0.11,
        liquidity_exposure_headroom=1_000.0,
    )

    assert [routing.request_type for routing in routings] == [
        otb.WITHIN_OTB,
        otb.WITHIN_OTB,
    ]

def test_a_band_cleared_buy_does_not_charge_its_overage_twice():
    """The band's aggregate ceiling is standing + band, not less than that.

    A cleared overage is charged to the band, so the standard envelope must not
    also absorb it. Otherwise standard OTB goes negative and the next buy's
    overage silently includes the prior one.
    """
    limits = Settings()
    candidates = [
        otb.RoutingCandidate(sku="SKU-A", landed=105.0, freight=0.0, mode="ocean"),
        otb.RoutingCandidate(sku="SKU-B", landed=1.0, freight=0.0, mode="ocean"),
        otb.RoutingCandidate(sku="SKU-C", landed=5.0, freight=0.0, mode="ocean"),
    ]
    routings = otb.route_batch(
        settings=limits,
        candidates=candidates,
        remaining=100.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1), budget=0.0, committed=0.0, source="unset"
        ),
        band_remaining=10.0,
    )
    # 105 + 1 = 106 fits the 110 ceiling; adding 5 more does not.
    assert [routing.request_type for routing in routings] == [
        otb.WITHIN_OTB,
        otb.WITHIN_OTB,
        otb.OVER_OTB,
    ]
    assert routings[0].band_draw == pytest.approx(5.0)
    assert routings[1].band_draw == pytest.approx(1.0)
    assert sum(routing.band_draw for routing in routings) <= 10.0


def test_cent_level_float_error_does_not_reject_an_exact_ceiling_plan():
    """100.01 then 9.99 against OTB 100 and band 10 sums to the exact ceiling.

    Charging 0.01 to the band leaves 9.989999... in float; the comparison must
    read that as the 9.99 it is, not route the second buy back to Finance.
    """
    limits = Settings()
    candidates = [
        otb.RoutingCandidate(sku="SKU-A", landed=100.01, freight=0.0, mode="ocean"),
        otb.RoutingCandidate(sku="SKU-B", landed=9.99, freight=0.0, mode="ocean"),
    ]
    routings = otb.route_batch(
        settings=limits,
        candidates=candidates,
        remaining=100.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1), budget=0.0, committed=0.0, source="unset"
        ),
        band_remaining=10.0,
    )
    assert [routing.request_type for routing in routings] == [
        otb.WITHIN_OTB,
        otb.WITHIN_OTB,
    ]
    assert sum(routing.band_draw for routing in routings) == pytest.approx(10.0)


def test_the_double_count_fix_holds_with_the_overage_reversed():
    """Same 105-then-1 scenario, partitioned the other way: 1 then 105.

    Order should not matter to the aggregate ceiling. Whichever buy clears
    first must not eat into headroom the second buy still needs.
    """
    limits = Settings()
    candidates = [
        otb.RoutingCandidate(sku="SKU-A", landed=1.0, freight=0.0, mode="ocean"),
        otb.RoutingCandidate(sku="SKU-B", landed=105.0, freight=0.0, mode="ocean"),
    ]
    routings = otb.route_batch(
        settings=limits,
        candidates=candidates,
        remaining=100.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1), budget=0.0, committed=0.0, source="unset"
        ),
        band_remaining=10.0,
    )
    # 1 + 105 = 106 still fits the 110 ceiling either way round.
    assert [routing.request_type for routing in routings] == [
        otb.WITHIN_OTB,
        otb.WITHIN_OTB,
    ]
    assert routings[0].band_draw == pytest.approx(0.0)
    assert routings[1].band_draw == pytest.approx(6.0)
    assert sum(routing.band_draw for routing in routings) <= 10.0


def test_a_buy_landing_exactly_on_the_aggregate_ceiling_clears():
    """The ceiling is standing + band inclusive, not exclusive.

    A single buy that draws the band down to precisely zero should still
    clear on the band rather than tip into over_otb.
    """
    limits = Settings()
    candidates = [
        otb.RoutingCandidate(sku="SKU-A", landed=110.0, freight=0.0, mode="ocean"),
    ]
    routings = otb.route_batch(
        settings=limits,
        candidates=candidates,
        remaining=100.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1), budget=0.0, committed=0.0, source="unset"
        ),
        band_remaining=10.0,
    )
    assert routings[0].request_type == otb.WITHIN_OTB
    assert routings[0].band_draw == pytest.approx(10.0)


def test_the_tolerance_band_never_clears_an_authority_or_air_exception():
    """A small overage does not make a big order or an air premium routine."""
    limits = Settings()
    over_authority = otb.route(
        settings=limits,
        landed=limits.purchasing.po_authority_limit + 1_000.0,
        freight=0.0,
        mode="ocean",
        remaining=limits.purchasing.po_authority_limit,
        band_remaining=500_000.0,
    )
    air = otb.route(
        settings=limits,
        landed=100_000.0,
        freight=limits.purchasing.air_expedite_limit + 1_000.0,
        mode="air",
        remaining=1_000_000.0,
        band_remaining=500_000.0,
    )
    assert over_authority.request_type == otb.OVER_AUTHORITY
    assert air.request_type == otb.AIR_EXPEDITE


def advisory_settings(on_error: str = "halt") -> Settings:
    """Test settings with the month's envelope advisory rather than binding."""
    s = settings(on_error)
    s.purchasing.otb_mode = otb.ADVISORY_MODE
    return s


def test_an_advisory_envelope_clears_a_buy_it_cannot_fund():
    """The overage is recorded on the routing instead of routed to Finance."""
    routing = otb.route(
        settings=advisory_settings(),
        landed=400_000.0,
        freight=0.0,
        mode="ocean",
        remaining=100_000.0,
    )
    assert routing.request_type == otb.WITHIN_OTB
    assert not routing.is_exception
    assert routing.advisory_overage == pytest.approx(300_000.0)
    assert routing.band_draw == 0.0
    assert "advisory open-to-buy" in routing.reason


def test_an_advisory_envelope_still_sends_authority_and_air_to_finance():
    """Mode changes what the budget does, not who prices speed or scale."""
    limits = advisory_settings()
    over_authority = otb.route(
        settings=limits,
        landed=limits.purchasing.po_authority_limit + 1_000.0,
        freight=0.0,
        mode="ocean",
        remaining=0.0,
    )
    air = otb.route(
        settings=limits,
        landed=100_000.0,
        freight=limits.purchasing.air_expedite_limit + 1_000.0,
        mode="air",
        remaining=0.0,
    )
    assert over_authority.request_type == otb.OVER_AUTHORITY
    assert air.request_type == otb.AIR_EXPEDITE


def test_advisory_overages_sum_to_the_month_overrun():
    """A batch's recorded overages add up to what it committed past the budget.

    Cleared overruns charge the running balance, so it goes under water. Each
    later buy is then wholly past the envelope and must be counted once, not
    once plus the deficit that preceded it.
    """
    candidates = [
        otb.RoutingCandidate(
            sku=f"SKU-{index}", landed=100_000.0, freight=0.0, mode="ocean"
        )
        for index in range(4)
    ]
    routings = otb.route_batch(
        settings=advisory_settings(),
        candidates=candidates,
        remaining=150_000.0,
        recovery=otb.RecoveryOTBPosition(
            month=date(2026, 3, 1), budget=0.0, committed=0.0, source="unset"
        ),
    )
    assert [routing.request_type for routing in routings] == [otb.WITHIN_OTB] * 4
    assert sum(routing.advisory_overage for routing in routings) == pytest.approx(
        400_000.0 - 150_000.0
    )


def test_an_advisory_envelope_does_not_ring_fence_a_recovery_buy():
    """Marking it `recovery_otb` would hold it to that envelope's own ceiling.

    There is nothing to carve a carve-out out of when the standard envelope
    refuses nothing, so the buy clears as an ordinary advisory overrun.
    """
    recovery = otb.RecoveryOTBPosition(
        month=date(2026, 3, 1),
        budget=500_000.0,
        committed=0.0,
        source="finance",
        sku_allowlist=frozenset({"SKU-0101"}),
    )
    binding = otb.route(
        settings=settings(),
        landed=400_000.0,
        freight=0.0,
        mode="ocean",
        remaining=0.0,
        sku="SKU-0101",
        recovery=recovery,
    )
    advisory = otb.route(
        settings=advisory_settings(),
        landed=400_000.0,
        freight=0.0,
        mode="ocean",
        remaining=0.0,
        sku="SKU-0101",
        recovery=recovery,
    )
    assert binding.request_type == otb.RECOVERY_OTB
    assert advisory.request_type == otb.WITHIN_OTB
    assert advisory.advisory_overage == pytest.approx(400_000.0)


def test_binding_mode_is_the_default_and_still_refuses_the_same_buy():
    """The mode is opt-in: nothing above changes what a default run does."""
    assert Settings().purchasing.otb_mode == "binding"
    routing = otb.route(
        settings=Settings(),
        landed=400_000.0,
        freight=0.0,
        mode="ocean",
        remaining=100_000.0,
    )
    assert routing.request_type == otb.OVER_OTB
    assert routing.advisory_overage == 0.0


def test_the_advisory_mode_prompts_reframe_the_envelope_for_both_roles():
    """The planner must not be told an advisory budget will bounce its buys."""
    binding_finance = personas.persona_for("finance", settings())
    advisory_finance = personas.persona_for("finance", advisory_settings())
    binding_supply = personas.persona_for("supply_chain", settings())
    advisory_supply = personas.persona_for("supply_chain", advisory_settings())

    assert binding_finance == personas.persona_for("finance")
    assert "signal here, not a control" in advisory_finance
    assert "available revolver capacity first" in advisory_finance
    assert "budget, not through approvals" not in advisory_finance

    assert binding_supply == personas.persona_for("supply_chain")
    assert "Two things still bounce back" in advisory_supply
    assert "past what is left in the month's open-to-buy" not in advisory_supply
    # Whatever the mode, the two limits that are not about the budget stay.
    for prompt in (advisory_finance, advisory_supply):
        assert "delegated authority limit" in prompt
        assert "expedite limit" in prompt


def test_every_persona_is_pointed_at_the_company_direction():
    """The section is at the top of every briefing; every prompt must use it."""
    for role in dashboards.ROLES:
        prompt = personas.persona_for(role)
        assert "Company direction" in prompt, role
        assert "Growth is the standing goal" in prompt, role
        assert "say so plainly in your memo" in prompt, role


def test_the_finance_persona_treats_growth_as_the_objective():
    """Funding good buys fast and refusing bad ones is one job, in both modes."""
    binding = personas.persona_for("finance", settings())
    advisory = personas.persona_for("finance", advisory_settings())

    for prompt in (binding, advisory):
        flat = " ".join(prompt.split())
        assert (
            "fund the plan and you are the brake on it — one job, not two"
            in flat
        )
        # Both errors stay priced: the unfunded season and the early cover.
        assert "did funding ever become the reason a good buy did not happen" in flat
        assert "Judge yourself on two questions of equal weight" in flat
        # Posture, not physics: the real gates are still described as binding.
        assert "not yours to wish away" in prompt
    advisory_flat = " ".join(advisory.split())
    assert "apply the capital-structure waterfall before seeking permanent capital" in advisory_flat
    assert "Financing arranged the week a release is blocked is weeks too late" in advisory_flat
    assert "size the envelope for the demand" in " ".join(binding.split())


def test_the_finance_persona_applies_the_funding_waterfall():
    """Financing tools are ordered by what they fund, not presented as peers."""
    for prompt in (
        personas.persona_for("finance", settings()),
        personas.persona_for("finance", advisory_settings()),
    ):
        flat = " ".join(prompt.split())
        assert "Capital-structure waterfall — apply it in this order" in flat
        assert "working capital with operating cash and available revolver" in flat
        assert "Fund long-lived capex with term debt" in flat
        assert "Never issue equity for an ordinary purchase-order timing gap" in flat
        assert "revolver is the default facility for self-liquidating working capital" in flat
        assert "revolver is your buffer, not your funding" not in flat
        assert "raise equity or a facility" not in flat


def test_finance_schema_describes_each_financing_tool_in_waterfall_order():
    schema = json_schema_for(FinancePlan)["$defs"]
    loan = schema["LoanRequest"]["properties"]
    capital = schema["CapitalRaiseRequest"]["properties"]

    assert "long-lived capex" in loan["amount"]["description"]
    assert "revolver" in loan["amount"]["description"]
    assert "useful life" in loan["requested_term_months"]["description"]
    assert "revolver capacity" in capital["instrument"]["description"]
    assert "not an equity use of proceeds" in capital["use_of_proceeds"]["description"]


def test_the_finance_persona_sizes_the_envelope_off_cash():
    """An envelope set without looking at cash is set from the last number seen."""
    for prompt in (
        personas.persona_for("finance", settings()),
        personas.persona_for("finance", advisory_settings()),
    ):
        flat = " ".join(prompt.split())
        assert "Size that number off cash" in prompt
        assert "**Cash capacity**" in prompt
        # Available liquidity already counts the undrawn revolver, so the
        # capacity figure is a post-draw number. A CFO who reads it as spendable
        # cash double-counts the credit line.
        assert "it counts\n  the undrawn revolver" in prompt
        assert "capacity is a financing decision" in prompt
        assert "leaving growth unfunded" in flat


def test_finance_sees_the_cash_behind_its_open_to_buy(tmp_path):
    """Finance overrides the envelope, so the cash arithmetic sits beside the
    lever rather than four sections above it.

    The band moved from 9,000 to 9,700 for three audit disclosures, none of them
    a new section: that the cash and balance-sheet figures are the previous
    day's close, that `Direction` scores a financing inflow as `Worsening` and
    still asserts a direction on a zero prior window, and that the section the
    covenant instructions point at renders only when it has rows. Each replaces
    a false belief the briefing was creating rather than adding context, so the
    budget widened instead of one of them being dropped.

    It moved again, to 9,850, for four more of the same kind: that both runway
    numerators are cash *plus the undrawn revolver* and neither burn counts
    term-loan principal, that the cash-capacity block does not deduct the
    unreleased procurement queue, that the AP figure has no lower bound and so
    includes everything already past due, and that the exception and outcome
    tables are truncated at 20 and 12 rows. Each is a number Finance could
    otherwise read as complete and act on. The wording was cut three times before
    the band moved, and the shared 10,000 ceiling still has real slack under it.
    """
    conn = build_world(tmp_path, "otb-funding.duckdb")
    run_tick(conn, 40, echo_sanity=False)
    monday = START_DATE + timedelta(days=40)

    for mode in (settings(), advisory_settings()):
        funding = otb.baseline_funding(conn, mode, monday)
        text = dashboards.render_briefing("finance", conn, monday, settings=mode)
        assert "Cash capacity over those 6 weeks" in text
        for value in (
            funding.cash_capacity,
            funding.available_liquidity,
            funding.minimum_buffer,
            funding.horizon_collections,
            funding.horizon_burn,
            funding.closing_cash,
            funding.credit_headroom,
        ):
            assert f"${value:,.0f}" in text, value
        assert "still undrawn on the credit line" in text
        assert "is cash in the account" in text
        # The trims that paid for this block must not have cost the budget.
        assert len(text) < 9_850, f"{mode.purchasing.otb_mode} finance: {len(text)}"
    conn.close()


def test_capped_customer_document_rows_still_account_for_every_kind(tmp_path):
    """The table shows one example per routine kind, so the roll-up beside it has
    to carry the count and value of every kind or the cap hides documents."""
    conn = build_world(tmp_path, "document-rollup.duckdb")
    run_tick(conn, 40, echo_sanity=False)
    monday = START_DATE + timedelta(days=40)
    window = monday - timedelta(days=28)
    kinds = conn.execute(
        """
        WITH docs AS (
            SELECT receipt_date AS d, 'customer_receipt' AS document_type,
                   receipt_type AS kind, amount::DOUBLE AS amount, status
            FROM finance.customer_receipts
            UNION ALL
            SELECT credit_date, 'customer_credit', credit_type,
                   amount::DOUBLE, status
            FROM finance.customer_credits
        )
        SELECT document_type, kind, status, count(*), sum(amount)
        FROM docs WHERE d >= ? AND d < ? GROUP BY ALL
        """,
        [window, monday],
    ).fetchall()
    text = dashboards.render_briefing("finance", conn, monday, settings=settings())
    conn.close()

    assert len(kinds) > 1, "fixture no longer exercises more than one kind"
    for document_type, kind, status, documents, amount in kinds:
        assert (
            f"{documents:,} {document_type} / {kind} ({status}) ${amount:,.0f}" in text
        ), f"{document_type}/{kind}/{status} is unaccounted for"


def test_the_derived_envelope_is_exactly_its_funding_terms(tmp_path):
    """`baseline_funding` is the formula, not a second opinion about it."""
    conn = build_world(tmp_path, "otb-funding-terms.duckdb")
    run_tick(conn, 30, echo_sanity=False)
    monday = START_DATE + timedelta(days=30)
    funding = otb.baseline_funding(conn, settings(), monday)
    assert funding.baseline == otb.inventory_otb_baseline(conn, settings(), monday)
    assert funding.cash_capacity == pytest.approx(
        funding.available_liquidity
        - funding.minimum_buffer
        + funding.horizon_collections
        - funding.horizon_burn
    )
    assert funding.fundable == pytest.approx(funding.committed + funding.cash_capacity)
    conn.close()


def test_a_cash_starved_envelope_says_so_rather_than_looking_derived():
    """The floor keeps the envelope workable; it must not read as funded."""
    starved = otb.OTBFunding(
        horizon_weeks=6.0,
        plan=1_000_000.0,
        closing_cash=120_000.0,
        available_liquidity=120_000.0,
        minimum_buffer=100_000.0,
        horizon_collections=80_000.0,
        horizon_burn=300_000.0,
        committed=0.0,
        credit_headroom=0.0,
    )
    assert starved.cash_capacity == pytest.approx(-200_000.0)
    assert starved.baseline == pytest.approx(500_000.0)
    assert starved.floor_binding
    assert starved.unfunded_above_floor == pytest.approx(700_000.0)

    funded = replace(starved, horizon_collections=900_000.0)
    assert funded.baseline == pytest.approx(620_000.0)
    assert not funded.floor_binding
    assert funded.unfunded_above_floor == 0.0


def test_a_refused_purchase_survives_a_month_of_routine_finance_outcomes(tmp_path):
    """The outcome tables group repeats to stay short. Grouping may compress
    routine volume; it may never let volume push out a refusal."""
    conn = build_world(tmp_path, "p2p-grouping.duckdb")
    seed_date = START_DATE + timedelta(days=1)
    record_event(
        conn,
        event_id="EVT-P2P-OLD-REFUSAL",
        sim_date=seed_date,
        workflow="procure_to_pay",
        event_type="release_purchase_order",
        actor_type="system",
        actor_id="erp",
        causation_type="schedule",
        causation_id="OLD-REFUSAL",
        correlation_id="OLD-REFUSAL",
        document_type="purchase_request",
        document_id="POR-OLD-REFUSED",
        outcome="rejected",
        reason_code="insufficient_liquidity",
    )
    for day in range(2, 32):
        for index in range(3):
            record_event(
                conn,
                event_id=f"EVT-P2P-ROUTINE-{day:02d}-{index}",
                sim_date=START_DATE + timedelta(days=day),
                workflow="procure_to_pay",
                event_type="pay_supplier_bill",
                actor_type="system",
                actor_id="finance",
                causation_type="schedule",
                causation_id=f"ROUTINE-{day:02d}-{index}",
                correlation_id=f"ROUTINE-{day:02d}-{index}",
                document_type="payment",
                document_id=f"PAY-ROUTINE-{day:02d}-{index}",
                outcome="accepted",
                to_status="paid",
                reason_code="applied",
            )
    text = dashboards.render_briefing(
        "finance", conn, START_DATE + timedelta(days=32), settings=settings()
    )
    conn.close()
    assert "POR-OLD-REFUSED" in text
    assert "insufficient_liquidity" in text
    # And the 90 routine payments are one row carrying their count.
    assert "| 90 |" in text


def test_finance_sets_the_budget_and_it_takes_effect(tmp_path):
    conn = build_world(tmp_path, "setotb.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)

    payloads = full_payloads()
    payloads["FinancePlan"] = dict(
        canned_finance_plan(""), inventory_otb=3_000_000.0,
        approved_po_ids=[], denied_po_ids=[],
    )
    run_weekly_agents(
        conn, settings(), monday, AgentRunner(settings(), backend=FakeLLM(payloads))
    )

    budget, source = otb.budget_in_force(conn, settings(), monday)
    assert budget == 3_000_000.0
    assert source == "finance"

    # And it reaches the planner's briefing the following week.
    briefing = dashboards.render_briefing(
        "supply_chain", conn, monday + timedelta(days=7), settings=settings()
    )
    assert "$3,000,000" in briefing
    conn.close()


def test_the_envelope_is_the_buying_plan_when_cash_can_fund_it(tmp_path):
    """With no Finance override, the derived envelope sets the month."""
    conn = build_world(tmp_path, "derivedotb.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)

    budget, source = otb.budget_in_force(conn, settings(), monday)

    assert otb.inventory_otb_baseline(conn, settings(), monday) == pytest.approx(
        settings().purchasing.default_monthly_otb
    )
    assert (budget, source) == (
        settings().purchasing.default_monthly_otb,
        "formula",
    )
    conn.close()


def test_a_cash_squeeze_narrows_the_envelope_but_only_to_a_floor(tmp_path):
    """The budget cannot be the reason a company that needs stock stops buying."""
    conn = build_world(tmp_path, "squeezedotb.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)
    plan = settings().purchasing.default_monthly_otb

    conn.execute(
        "UPDATE finance.cash_daily SET available_liquidity = 0, "
        "cash_in_dtc = 0, cash_in_wholesale_ar = 0 WHERE sim_date < ?",
        [monday],
    )

    squeezed = otb.inventory_otb_baseline(conn, settings(), monday)

    assert squeezed == pytest.approx(otb.OTB_CASH_FLOOR_SHARE * plan)
    assert 0 < squeezed < plan
    conn.close()


def test_an_out_of_band_envelope_override_is_clamped_and_logged(tmp_path):
    conn = build_world(tmp_path, "clampotb.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)
    baseline = otb.inventory_otb_baseline(conn, settings(), monday)

    payloads = full_payloads()
    payloads["FinancePlan"] = dict(
        canned_finance_plan(""), inventory_otb=10 * baseline,
        approved_po_ids=[], denied_po_ids=[],
    )
    run_weekly_agents(
        conn, settings(), monday, AgentRunner(settings(), backend=FakeLLM(payloads))
    )

    budget, source = otb.budget_in_force(conn, settings(), monday)
    assert budget == pytest.approx(otb.OTB_OVERRIDE_HIGH * baseline)
    assert source == "finance"
    # The clamp is evidence, and the recorded decision carries what took effect.
    assert conn.execute(
        "SELECT count(*) FROM sim.run_log WHERE sim_date = ? AND level = 'WARN' "
        "AND component = 'agents.finance' AND message LIKE '%inventory OTB%'",
        [monday],
    ).fetchone()[0] == 1
    stored = json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.decisions WHERE sim_date = ? "
            "AND agent_role = 'finance'",
            [monday],
        ).fetchone()[0]
    )
    assert stored["inventory_otb"] == pytest.approx(
        otb.OTB_OVERRIDE_HIGH * baseline
    )
    conn.close()


def test_closing_the_envelope_is_still_available_to_finance(tmp_path):
    """Underbuying is instrumented, so the override floor does not fight it."""
    conn = build_world(tmp_path, "zerootb.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)
    baseline = otb.inventory_otb_baseline(conn, settings(), monday)

    assert otb.clamp_inventory_otb(0.0, baseline) == 0.0
    assert otb.clamp_inventory_otb(baseline / 4, baseline) == baseline / 4
    conn.close()


def test_purchasing_thresholds_sit_above_routine_buys():
    """Guards the calibration. Routine POs for the reference company run a
    median of ~$286k and a p90 of ~$651k; thresholds below that turn every
    replenishment into an exception and the budget stops meaning anything."""
    from agentic_company.config import load_settings

    for cfg in (Settings(), load_settings("config.toml")):
        limits = cfg.purchasing
        assert limits.po_authority_limit >= 651_000, "below the p90 of routine buys"
        assert limits.default_monthly_otb >= 2 * limits.po_authority_limit
        assert limits.board_escalation_multiple >= 1.0


def test_air_freight_costs_more_budget_than_ocean():
    """Landed cost is the unit of account, so expediting crowds out other buys."""
    _freight_ocean, ocean = otb.landed_cost(10_000, 12.92, 1.05)
    air_freight, air = otb.landed_cost(10_000, 12.92, 4.30)
    assert air > ocean
    assert air_freight == pytest.approx(43_000.0)
    assert air - ocean == pytest.approx(32_500.0)


def test_ceo_opens_reqs_and_finance_rules_on_them_including_its_own(tmp_path):
    conn = build_world(tmp_path, "reqs.duckdb")
    run_tick(conn, 30, echo_sanity=False)
    sop_day = date(2026, 4, 6)
    runner = AgentRunner(settings(), backend=FakeLLM(full_payloads()))

    run_monthly_sop(conn, settings(), sop_day, runner)
    opened = conn.execute(
        "SELECT department_id, status, requested_by FROM hr.requisitions "
        "WHERE sim_date = ? ORDER BY req_id",
        [sop_day],
    ).fetchall()
    # Two warehouse heads plus one finance head, one row per seat.
    assert len(opened) == 3
    assert all(status == "pending" and by == "ceo" for _d, status, by in opened)
    assert {d for d, _s, _b in opened} == {"DEPT-WAREHOUSE", "DEPT-FINANCE"}

    run_weekly_agents(conn, settings(), sop_day, runner)
    ruled = conn.execute(
        "SELECT status, approved_by, expected_start_date FROM hr.requisitions "
        "WHERE sim_date = ? AND department_id = 'DEPT-FINANCE'",
        [sop_day],
    ).fetchone()
    assert ruled[0] == "approved", "Finance must be able to fund its own team"
    assert ruled[1] == "finance"
    assert ruled[2] > sop_day, "a hire takes weeks to arrive"
    conn.close()


def test_unknown_department_on_a_req_is_dropped(tmp_path):
    conn = build_world(tmp_path, "baddept.duckdb")
    run_tick(conn, 30, echo_sanity=False)
    sop_day = date(2026, 4, 6)

    payloads = full_payloads()
    payloads["CEODecision"] = dict(
        CANNED_CEO,
        headcount_requests=[
            {"department_id": "DEPT-IMAGINARY", "role_title": "Chief Vibes Officer",
             "headcount": 1, "salary": 200_000.0, "justification": "Vibes."}
        ],
    )
    run_monthly_sop(
        conn, settings(), sop_day, AgentRunner(settings(), backend=FakeLLM(payloads))
    )
    assert conn.execute(
        "SELECT count(*) FROM hr.requisitions WHERE sim_date = ?", [sop_day]
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM sim.run_log WHERE component = 'agents.ceo' AND level = 'WARN'"
    ).fetchone()[0] == 1
    conn.close()


def test_approved_requests_become_purchase_orders_with_deposits(tmp_path):
    conn = build_world(tmp_path, "release.duckdb")
    weekly, monthly = build_hooks(settings(), backend=FakeLLM(full_payloads()))
    run_tick(conn, 24, on_weekly_agents=weekly, on_monthly_sop=monthly, echo_sanity=False)

    released = conn.execute(
        "SELECT count(*) FROM ops.po_requests WHERE status = 'released' AND po_id IS NOT NULL"
    ).fetchone()[0]
    assert released > 0

    authority_mismatches = conn.execute(
        "SELECT count(*) FROM ops.po_requests r "
        "JOIN ops.purchase_orders p ON p.po_id = r.po_id "
        "WHERE r.status = 'released' "
        "AND p.approved_by <> coalesce(r.approved_by, r.decided_by)"
    ).fetchone()[0]
    assert authority_mismatches == 0

    # The deposit landed in the same ledger as everything else, in the right bucket.
    deposits = conn.execute(
        "SELECT coalesce(sum(cash_out_deposits), 0) FROM finance.cash_daily"
    ).fetchone()[0]
    assert float(deposits) < 0

    # The exact briefing candidate set may be fully covered by the canned plan
    # or may need a fallback as demand evolves. The persisted completeness bit,
    # resolved lever, and line-level audit must always agree.
    review_auto = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'supply.auto_replenish_enabled' "
        "  AND sim_date = ?",
        [START_DATE + timedelta(days=21)],
    ).fetchone()[0]
    latest_auto = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'supply.auto_replenish_enabled' "
        "ORDER BY sim_date DESC LIMIT 1"
    ).fetchone()[0]
    fallback = conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE sim_date = ? AND event_type = 'replenishment_review' "
        "  AND to_status = 'mechanical_fallback' "
        "  AND reason_code = 'incomplete_plan_fallback_enabled'",
        [START_DATE + timedelta(days=21)],
    ).fetchone()[0]
    review_complete = json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.decisions "
            "WHERE decision_id = ?",
            [f"DEC-{START_DATE + timedelta(days=21):%Y%m%d}-supply_chain"],
        ).fetchone()[0]
    )["replenishment_review_complete"]
    assert review_auto == (0.0 if review_complete else 1.0)
    assert latest_auto == 1.0
    assert (fallback == 0) is review_complete
    conn.close()


def test_monthly_sop_writes_forecasts_and_launches_a_product_variant(tmp_path):
    conn = build_world(tmp_path, "sop.duckdb")
    run_tick(conn, 30, echo_sanity=False)
    sop_day = date(2026, 4, 6)  # first Monday of April

    result = run_monthly_sop(
        conn, settings(), sop_day, AgentRunner(settings(), backend=FakeLLM(full_payloads()))
    )
    assert result.failed == []
    assert result.ran == ["ceo", "sales", "product"]

    sku_forecasts = conn.execute(
        "SELECT count(*) FROM comms.forecasts WHERE sim_date = ? AND author_role = 'product' "
        "AND sku IS NOT NULL",
        [sop_day],
    ).fetchone()[0]
    assert sku_forecasts == len(FIXTURE_SKUS)

    channel_forecasts = conn.execute(
        "SELECT count(*) FROM comms.forecasts WHERE sim_date = ? AND channel IS NOT NULL",
        [sop_day],
    ).fetchone()[0]
    assert channel_forecasts == 1

    # Channel revenue is units times the price the ERP contracted, not the
    # number Sales narrated beside the units.
    units, revenue = conn.execute(
        "SELECT forecast_units, forecast_revenue FROM comms.forecasts "
        "WHERE sim_date = ? AND channel = 'wholesale'",
        [sop_day],
    ).fetchone()
    wholesale_price = conn.execute(
        "SELECT avg(wholesale_price) FROM wholesale.placements "
        "WHERE coalesce(status, 'active') = 'active' "
        "AND (start_date IS NULL OR start_date <= ?) "
        "AND (end_date IS NULL OR end_date >= ?)",
        [sop_day, sop_day],
    ).fetchone()[0]
    assert float(revenue) == round(units * float(wholesale_price), 2)
    narrated = CANNED_SALES["channel_forecasts"][0]["forecast_revenue"]
    assert float(revenue) != narrated

    # Draft-first S&OP lets the CEO approve Product's current proposal on the
    # same day, while the SKU still waits for its normal development lead time.
    capex_before_variant = conn.execute(
        "SELECT count(*), coalesce(sum(amount), 0) FROM finance.capex"
    ).fetchone()
    queued = conn.execute(
        "SELECT development_id, status, queued_date "
        "FROM ops.product_development_queue WHERE proposed_name = 'Ember'"
    ).fetchone()
    assert queued is not None
    assert queued[1:] == ("queued", sop_day)
    assert conn.execute(
        "SELECT count(*) FROM catalog.skus WHERE colorway = 'Ember'"
    ).fetchone()[0] == 0

    # Product capacity starts authorized work, then materializes the SKU only
    # after its configured development lead time.
    from agentic_company.engine import backoffice_capacity, product_capacity
    from agentic_company.engine.context import TickContext, build_day_context
    from agentic_company.engine.params import resolve_params
    from agentic_company.state import read_state

    state = read_state(conn)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    start_ctx = build_day_context(
        tick,
        date(2026, 5, 4),
        resolve_params(conn, date(2026, 5, 4), persist=False),
    )
    backoffice_capacity.run_day(start_ctx)
    product_capacity.run_day(start_ctx)
    planned = conn.execute(
        "SELECT planned_completion_date FROM ops.product_development_queue "
        "WHERE development_id = ?",
        [queued[0]],
    ).fetchone()[0]
    assert planned > date(2026, 5, 4)
    assert conn.execute(
        "SELECT count(*) FROM catalog.skus WHERE colorway = 'Ember'"
    ).fetchone()[0] == 0

    completion_ctx = build_day_context(
        tick,
        planned,
        resolve_params(conn, planned, persist=False),
    )
    backoffice_capacity.run_day(completion_ctx)
    product_capacity.run_day(completion_ctx)
    ember = conn.execute(
        "SELECT sku, product_id, launch_date FROM catalog.skus "
        "WHERE colorway = 'Ember'"
    ).fetchone()
    assert ember is not None, "development completion should materialize the SKU"
    assert ember[1] == "PRD-001"
    assert ember[2] > date(2026, 5, 4), "a product variant cannot land before it is produced"
    assert conn.execute(
        "SELECT count(*), coalesce(sum(amount), 0) FROM finance.capex"
    ).fetchone() == capex_before_variant, "a product variant must reuse existing tooling"
    conn.close()


def test_marketing_plan_moves_the_engine(tmp_path):
    """The canned plan halves paid social; the next day's sessions must follow.

    Runs in degrade mode on purpose: canning Marketing alone isolates its lever
    from Supply Chain's and Warehouse's, so the only difference between the two
    worlds is the spend. Under the default halt policy the first uncanned role
    would stop the run before Marketing was reached.
    """
    monday = START_DATE + timedelta(days=14)
    tuesday = monday + timedelta(days=1)

    baseline = build_world(tmp_path, "base.duckdb")
    run_tick(baseline, 16, echo_sanity=False)
    before = baseline.execute(
        "SELECT sessions FROM dtc.web_sessions_daily WHERE sim_date = ? AND channel = 'paid_social'",
        [tuesday],
    ).fetchone()[0]
    baseline.close()

    treated = build_world(tmp_path, "treated.duckdb")
    weekly, _monthly = build_hooks(
        degrading(), backend=FakeLLM({"MarketingPlan": canned_marketing_plan()})
    )
    run_tick(treated, 16, on_weekly_agents=weekly, echo_sanity=False)

    after = treated.execute(
        "SELECT sessions FROM dtc.web_sessions_daily WHERE sim_date = ? AND channel = 'paid_social'",
        [tuesday],
    ).fetchone()[0]
    assert after < before, f"paid social sessions did not drop: {before} -> {after}"

    spend = treated.execute(
        "SELECT spend FROM marketing.ad_spend_daily WHERE sim_date = ? AND channel = 'paid_social'",
        [tuesday],
    ).fetchone()[0]
    assert abs(float(spend) - 1000.0) < 1.0, "weekly $7,000 should spread to $1,000/day"

    warnings = treated.execute(
        "SELECT count(*) FROM sim.run_log WHERE level = 'WARN' AND component LIKE 'agents.%'"
    ).fetchone()[0]
    assert warnings > 0, "the three uncanned roles should have logged failures"
    treated.close()


def test_an_invented_channel_never_reaches_the_engine(tmp_path):
    """`WorldParams.channel()` creates whatever it is asked for, so a channel
    name the model made up would otherwise generate sessions out of nothing."""
    conn = build_world(tmp_path, "phantom.duckdb")
    run_tick(conn, 14, echo_sanity=False)
    monday = START_DATE + timedelta(days=14)

    payloads = full_payloads()
    payloads["MarketingPlan"] = dict(
        canned_marketing_plan(),
        spend_by_channel={"paid_social": 7_000.0, "tiktok_live": 50_000.0},
    )
    run_weekly_agents(
        conn, settings(), monday,
        AgentRunner(settings(), backend=FakeLLM(payloads)),
    )

    stored = json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.decisions WHERE sim_date = ? "
            "AND agent_role = 'marketing'",
            [monday],
        ).fetchone()[0]
    )
    assert set(stored["spend_by_channel"]) == {"paid_social"}
    # The dropped channel is what the audit needs to see; only the executable
    # half of the ask reaches the engine.
    assert stored["requested_spend_by_channel"] == {
        "paid_social": 7_000.0,
        "tiktok_live": 50_000.0,
    }

    run_tick(conn, 2, echo_sanity=False)
    channels = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT channel FROM dtc.web_sessions_daily"
        ).fetchall()
    ]
    assert "tiktok_live" not in channels
    conn.close()


def test_ceo_envelope_clamps_marketing_spend(tmp_path):
    conn = build_world(tmp_path, "envelope.duckdb")
    run_tick(conn, 30, echo_sanity=False)
    sop_day = date(2026, 4, 6)

    payloads = full_payloads()
    # $500k/month envelope is ~$116.7k/week; the plan asks for $21.7k, so it
    # passes. Ask for far more and it must be scaled back to the envelope.
    payloads["MarketingPlan"] = dict(
        canned_marketing_plan(),
        spend_by_channel={"paid_search": 900_000.0, "paid_social": 900_000.0},
    )
    runner = AgentRunner(settings(), backend=FakeLLM(payloads))
    run_monthly_sop(conn, settings(), sop_day, runner)
    run_weekly_agents(conn, settings(), sop_day, runner)

    stored = json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.decisions WHERE sim_date = ? "
            "AND agent_role = 'marketing'",
            [sop_day],
        ).fetchone()[0]
    )
    weekly_total = sum(stored["spend_by_channel"].values())
    assert abs(weekly_total - 500_000.0 * 7 / 30) < 1.0
    assert stored["requested_spend_by_channel"] == {
        "paid_search": 900_000.0,
        "paid_social": 900_000.0,
    }, "the clamp must not be the only surviving record of the ask"
    conn.close()


# ================================================================ error policy


def _day_is_empty(conn, sim_date) -> bool:
    """No trace of the day anywhere the agent phase or the engine writes."""
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM ground_truth.decisions WHERE sim_date = ?), "
        "       (SELECT count(*) FROM comms.memos WHERE sim_date = ?), "
        "       (SELECT count(*) FROM finance.pnl_daily WHERE sim_date = ?), "
        "       (SELECT count(*) FROM ground_truth.params_daily WHERE sim_date = ?)",
        [sim_date] * 4,
    ).fetchone()
    return counts == (0, 0, 0, 0)


def test_halt_mode_stops_the_line_and_rolls_the_day_back(tmp_path):
    conn = build_world(tmp_path, "halt.duckdb")
    run_tick(conn, 14, echo_sanity=False)  # through the Sunday before a Monday
    monday = START_DATE + timedelta(days=14)
    assert monday.weekday() == 0

    weekly, monthly = build_hooks(settings(), backend=FakeLLM({}))
    with pytest.raises(LineStopped) as raised:
        run_tick(conn, 1, on_weekly_agents=weekly, on_monthly_sop=monthly, echo_sanity=False)

    stopped = raised.value
    assert stopped.sim_date == monday
    assert stopped.role == "supply_chain", "the first role to run should be named"
    assert "Line stopped on" in str(stopped) and str(monday) in str(stopped)

    # The clock did not advance and the day left nothing behind.
    assert conn.execute("SELECT sim_date FROM sim.state").fetchone()[0] == monday - timedelta(days=1)
    assert _day_is_empty(conn, monday)
    conn.close()


def test_the_diagnosis_survives_the_rollback(tmp_path):
    """The run-log entry the failing phase wrote is inside the day's transaction
    and dies with it, so `run_tick` re-writes it afterwards. Without that the
    operator gets a stopped line and no record of why."""
    conn = build_world(tmp_path, "diag.duckdb")
    run_tick(conn, 14, echo_sanity=False)
    weekly, monthly = build_hooks(settings(), backend=FakeLLM({}))
    with pytest.raises(LineStopped) as raised:
        run_tick(conn, 1, on_weekly_agents=weekly, on_monthly_sop=monthly, echo_sanity=False)

    logged = conn.execute(
        "SELECT message, detail FROM sim.run_log WHERE level = 'ERROR' AND component = 'tick'"
    ).fetchall()
    assert len(logged) == 1
    assert "rolled back" in logged[0][0]
    assert "supply_chain" in logged[0][1], "the cause must be in the surviving record"

    carried = raised.value.failed_call_records
    assert len(carried) == settings().agents.max_attempts
    durable = conn.execute(
        "SELECT llm_call_id, "
        "try_cast(json_extract_string(request_json, '$.attempt') AS INTEGER), "
        "error FROM ground_truth.llm_calls WHERE sim_date = ? "
        "ORDER BY try_cast(json_extract_string(request_json, '$.attempt') AS INTEGER)",
        [raised.value.sim_date],
    ).fetchall()
    assert [row[0] for row in durable] == [
        record.llm_call_id for record in carried
    ]
    assert [row[1] for row in durable] == list(
        range(1, settings().agents.max_attempts + 1)
    )
    assert all("FakeLLM has no canned payload" in row[2] for row in durable)

    # Re-persisting the carried exception is an exact no-op, so a retry wrapper
    # cannot duplicate the machine-readable provider ledger.
    persist_llm_call_records(conn, carried)
    assert conn.execute(
        "SELECT count(*) FROM ground_truth.llm_calls WHERE sim_date = ?",
        [raised.value.sim_date],
    ).fetchone()[0] == len(carried)
    conn.close()


def test_the_run_resumes_from_the_failed_day_exactly_once(tmp_path):
    """Fix the problem, re-run, and the failed day completes — once."""
    conn = build_world(tmp_path, "resume.duckdb")
    run_tick(conn, 14, echo_sanity=False)
    monday = START_DATE + timedelta(days=14)

    broken_weekly, broken_monthly = build_hooks(settings(), backend=FakeLLM({}))
    with pytest.raises(LineStopped):
        run_tick(
            conn, 3, on_weekly_agents=broken_weekly, on_monthly_sop=broken_monthly,
            echo_sanity=False,
        )

    # Swap in a working backend — the operator "fixing the system" — and resume.
    weekly, monthly = build_hooks(settings(), backend=FakeLLM(full_payloads()))
    result = run_tick(
        conn, 3, on_weekly_agents=weekly, on_monthly_sop=monthly, echo_sanity=False
    )
    assert result.start_date == monday, "the run must resume from the day that failed"
    assert result.ok

    per_role = conn.execute(
        "SELECT agent_role, count(*) FROM ground_truth.decisions WHERE sim_date = ? "
        "GROUP BY agent_role ORDER BY agent_role",
        [monday],
    ).fetchall()
    assert per_role == [
        ("finance", 1), ("marketing", 1), ("supply_chain", 1), ("warehouse", 1)
    ], f"the resumed day must not double up: {per_role}"

    memos = conn.execute(
        "SELECT count(*), count(DISTINCT memo_id) FROM comms.memos WHERE sim_date = ?",
        [monday],
    ).fetchone()
    assert memos[0] == memos[1] == 4
    conn.close()


def test_halt_applies_to_the_dm_too(tmp_path):
    """The DM is not exempt. A week with no DM is a week with no weather, and
    nothing downstream can tell that apart from a genuinely calm market."""
    from agentic_company.agents import dm

    conn = build_world(tmp_path, "dmhalt.duckdb")
    run_tick(conn, 14, echo_sanity=False)
    monday = START_DATE + timedelta(days=14)
    runner = AgentRunner(settings(), backend=FakeLLM({}))

    with pytest.raises(LineStopped) as raised:
        dm.run_weekly_turn(conn, settings(), monday, runner)
    assert raised.value.role == "dm"
    assert raised.value.purpose == "weekly_turn"

    # And degrade mode still leaves the world unchanged rather than raising.
    assert dm.run_weekly_turn(conn, degrading(), monday, runner) is None
    conn.close()


def test_calibration_failure_also_stops_the_line(tmp_path, monkeypatch):
    """Calibration drives the bias nudges, so losing it silently un-designs the
    forecast bias the dataset is built around."""
    conn = build_world(tmp_path, "calhalt.duckdb")
    run_tick(conn, 30, echo_sanity=False)

    def boom(*_args, **_kwargs):
        raise RuntimeError("calibration exploded")

    monkeypatch.setattr(calibration, "run_calibration", boom)
    runner = AgentRunner(settings(), backend=FakeLLM(full_payloads()))
    with pytest.raises(LineStopped) as raised:
        run_monthly_sop(conn, settings(), date(2026, 4, 6), runner)
    assert raised.value.role == "calibration"
    conn.close()


def test_a_weekly_applier_failure_is_a_resumable_line_stop(tmp_path, monkeypatch):
    """Deterministic application sits inside the same boundary as the call.

    An applier that raises has usually already written part of the day, so the
    operator needs the resumable stop rather than a raw traceback.
    """
    from agentic_company.agents import weekly_actions

    conn = build_world(tmp_path, "applyhalt.duckdb")
    run_tick(conn, 14, echo_sanity=False)
    monday = START_DATE + timedelta(days=14)

    def boom(*_args, **_kwargs):
        raise RuntimeError("marketing application exploded")

    monkeypatch.setattr(weekly_actions, "apply_marketing", boom)
    runner = AgentRunner(settings(), backend=FakeLLM(full_payloads()))
    with pytest.raises(LineStopped) as raised:
        run_weekly_agents(conn, settings(), monday, runner)
    assert (raised.value.role, raised.value.purpose) == (
        "marketing",
        "weekly_apply",
    )
    assert "re-run `sim tick`" in str(raised.value)
    conn.close()


def test_a_monthly_applier_failure_is_a_resumable_line_stop(tmp_path, monkeypatch):
    from agentic_company.agents import departments

    conn = build_world(tmp_path, "applyhaltsop.duckdb")
    run_tick(conn, 30, echo_sanity=False)

    def boom(*_args, **_kwargs):
        raise RuntimeError("ceo application exploded")

    monkeypatch.setattr(departments, "_apply_ceo", boom)
    runner = AgentRunner(settings(), backend=FakeLLM(full_payloads()))
    with pytest.raises(LineStopped) as raised:
        run_monthly_sop(conn, settings(), date(2026, 4, 6), runner)
    assert (raised.value.role, raised.value.purpose) == (
        "ceo",
        "monthly_sop_apply",
    )
    conn.close()


def test_degrade_mode_keeps_the_day_running(tmp_path):
    """The dev-only policy: every role fails, the tick still completes, and the
    physics still runs on the previous period's levers.

    This is what `halt` exists to prevent. Ten days of revenue with zero
    decisions behind them is a dataset that looks healthy and is not.
    """
    conn = build_world(tmp_path, "allfail.duckdb")
    weekly, monthly = build_hooks(degrading(), backend=FakeLLM({}))
    result = run_tick(conn, 10, on_weekly_agents=weekly, on_monthly_sop=monthly, echo_sanity=False)

    assert result.days_run == 10
    assert result.ok
    days_with_revenue = conn.execute(
        "SELECT count(*) FROM finance.pnl_daily WHERE net_revenue > 0"
    ).fetchone()[0]
    assert days_with_revenue == 10
    assert conn.execute("SELECT count(*) FROM ground_truth.decisions").fetchone()[0] == 0

    warned = conn.execute(
        "SELECT count(*) FROM sim.run_log WHERE level = 'WARN' AND component LIKE 'agents.%'"
    ).fetchone()[0]
    assert warned > 0, "degrading silently would leave no trace at all"
    conn.close()


def test_agent_output_is_not_duplicated_when_a_day_replays(tmp_path):
    conn = build_world(tmp_path, "replay.duckdb")
    monday = START_DATE + timedelta(days=14)
    runner = AgentRunner(settings(), backend=FakeLLM(full_payloads()))
    run_tick(conn, 14, echo_sanity=False)

    run_weekly_agents(conn, settings(), monday, runner)
    run_weekly_agents(conn, settings(), monday, runner)

    counts = conn.execute(
        "SELECT (SELECT count(*) FROM ground_truth.decisions WHERE sim_date = ?), "
        "       (SELECT count(*) FROM comms.memos WHERE sim_date = ?)",
        [monday, monday],
    ).fetchone()
    assert counts == (4, 4)
    conn.close()


def test_demand_backed_release_replays_without_otb_side_effects(tmp_path):
    """Demand-backed releases do not consume a delegated OTB band."""
    conn = build_world(tmp_path, "band-replay.duckdb")
    run_tick(conn, 21, echo_sanity=False)
    monday = START_DATE + timedelta(days=21)

    tight = Settings()
    tight.purchasing.po_authority_limit = 750_000.0
    envelope = otb.committed_this_month(conn, monday) + 250_000.0
    _set_standing_otb(conn, monday - timedelta(days=7), envelope)
    _make_skus_short(conn, "SKU-0101", "SKU-0102")
    payloads = full_payloads()
    payloads["SupplyPlan"] = {
        "purchase_orders": [
            {"sku": sku, "qty": 10_000, "supplier_id": "SUP-001",
             "freight": "ocean", "needed_by": None}
            for sku in ("SKU-0101", "SKU-0102")
        ],
        "reorder_point_updates": [],
        "liquidation_proposals": [],
        "expedite_skus": [],
        "rationale": "Both buys are needed for the same replenishment cycle.",
        "memo_summary": "Two buys, the second marginally over budget.",
    }
    payloads["FinancePlan"] = dict(
        canned_finance_plan(""),
        inventory_otb=envelope,
        approved_po_ids=[],
        denied_po_ids=[],
    )
    runner = AgentRunner(tight, backend=FakeLLM(payloads))

    run_weekly_agents(conn, tight, monday, runner)
    first = conn.execute(
        "SELECT document_id, detail FROM workflow.events "
        "WHERE event_type = 'open_to_buy_band_clearance'"
    ).fetchall()
    run_weekly_agents(conn, tight, monday, runner)

    assert len(first) == 0
    assert conn.execute(
        "SELECT document_id, detail FROM workflow.events "
        "WHERE event_type = 'open_to_buy_band_clearance'"
    ).fetchall() == first
    conn.close()


# ================================================================ calibration


def _seed_forecast(conn, sim_date, month, sku, units):
    conn.execute(
        "INSERT OR REPLACE INTO comms.forecasts (forecast_id, sim_date, forecast_month, sku, "
        "channel, forecast_units, forecast_revenue, author_role, method, confidence) "
        "VALUES (?, ?, ?, ?, NULL, ?, 0, 'product', 'test', 0.5)",
        [f"FC-{month:%Y%m}-{sku}", sim_date, month, sku, units],
    )


def test_calibration_splits_cohorts_and_applies_bands(tmp_path):
    conn = build_world(tmp_path, "calib.duckdb")
    run_tick(conn, 62, echo_sanity=False)  # through the end of April

    month = date(2026, 4, 1)
    actuals = dict(
        conn.execute(
            """
            SELECT sku, sum(units)::BIGINT FROM (
                SELECT sku, sum(qty) AS units FROM dtc.order_items
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
                UNION ALL
                SELECT sku, sum(qty_shipped) AS units FROM wholesale.wholesale_shipments
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            ) GROUP BY sku
            """,
            [month, date(2026, 5, 1), month, date(2026, 5, 1)],
        ).fetchall()
    )
    # Make one SKU a launch by giving it a recent launch date.
    conn.execute(
        "UPDATE catalog.skus SET launch_date = ? WHERE sku = 'SKU-0303'", [date(2026, 3, 1)]
    )
    # Forecast every SKU at exactly 0.90x actual — in band for winners, far
    # under band for the launch.
    for sku, units in actuals.items():
        _seed_forecast(conn, date(2026, 4, 6), month, sku, int(units * 0.90))

    cohorts = calibration.run_calibration(conn, settings(), date(2026, 5, 4))
    by_name = {c.cohort: c for c in cohorts}

    assert calibration.LAUNCH in by_name
    launch = by_name[calibration.LAUNCH]
    assert launch.band == (1.2, 1.6)
    assert not launch.in_band, "0.90x is well under the 1.2-1.6 launch band"
    assert launch.nudge and "under-planned newness" in launch.nudge

    assert any(c.cohort in (calibration.WINNER, calibration.ESTABLISHED) for c in cohorts)
    for cohort in cohorts:
        if cohort.cohort == calibration.WINNER:
            assert cohort.band == (0.85, 0.95)
            assert cohort.in_band and cohort.nudge is None
        if cohort.cohort == calibration.ESTABLISHED:
            assert cohort.band is None and cohort.nudge is None

    rows = conn.execute(
        "SELECT count(*), count(bias_ratio) FROM ground_truth.forecast_calibration "
        "WHERE forecast_month = ?",
        [month],
    ).fetchone()
    assert rows[0] == len(actuals)
    conn.close()


def test_nudges_push_bias_back_into_the_band_not_toward_one(tmp_path):
    conn = build_world(tmp_path, "nudge.duckdb")
    run_tick(conn, 62, echo_sanity=False)
    month = date(2026, 4, 1)
    conn.execute(
        "UPDATE catalog.skus SET launch_date = ? WHERE sku = 'SKU-0303'", [date(2026, 3, 1)]
    )
    # Only a winner carries the anchor nudge — established lines have no band —
    # and a winner is a line that grew month over month across both channels.
    # Whether the fixture grows one depends on where April sits on the seasonal
    # curve, so give one line explicit April growth rather than let the cohort
    # under test be skipped by the calendar.
    def channel_units(sku: str, start: date, end: date) -> int:
        return int(
            conn.execute(
                """
                SELECT coalesce(sum(units), 0)::BIGINT FROM (
                    SELECT sum(qty) AS units FROM dtc.order_items
                    WHERE sku = ? AND sim_date >= ? AND sim_date < ?
                    UNION ALL
                    SELECT sum(qty_shipped) AS units
                    FROM wholesale.wholesale_shipments
                    WHERE sku = ? AND sim_date >= ? AND sim_date < ?
                )
                """,
                [sku, start, end, sku, start, end],
            ).fetchone()[0]
        )

    growth = (
        channel_units("SKU-0101", date(2026, 3, 1), month)
        - channel_units("SKU-0101", month, date(2026, 5, 1))
        + 100
    )
    april_order = conn.execute(
        "SELECT order_id FROM dtc.orders WHERE sim_date >= ? AND sim_date < ? "
        "ORDER BY order_id LIMIT 1",
        [month, date(2026, 5, 1)],
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO dtc.order_items (order_item_id, order_id, sim_date, sku, qty, "
        " unit_price, discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('OI-WINNER-0101', ?, ?, 'SKU-0101', ?, 38.0, 0, 0, 0, 0)",
        [april_order, date(2026, 4, 15), max(100, growth)],
    )
    # Calibration scores a forecast against both channels, so the actuals here
    # have to be both channels too. Seeding against DTC alone makes "accurate"
    # mean whatever wholesale happened to ship that month, and the cohort a nudge
    # lands on then depends on the channel mix rather than on the bias under test.
    actuals = dict(
        conn.execute(
            """
            SELECT sku, sum(units)::BIGINT FROM (
                SELECT sku, sum(qty) AS units FROM dtc.order_items
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
                UNION ALL
                SELECT sku, sum(qty_shipped) AS units
                FROM wholesale.wholesale_shipments
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            ) GROUP BY sku
            """,
            [month, date(2026, 5, 1), month, date(2026, 5, 1)],
        ).fetchall()
    )
    # Forecast the core lines *accurately* — which is out of band, because this
    # company is supposed to under-forecast them.
    for sku, units in actuals.items():
        _seed_forecast(conn, date(2026, 4, 6), month, sku, int(units * 1.00))

    calibration.run_calibration(conn, settings(), date(2026, 5, 4))
    nudges = calibration.briefing_nudges(conn, settings(), date(2026, 5, 4))
    assert nudges, "an out-of-band month should produce nudges"
    joined = " ".join(nudges).lower()
    assert "anchor" in joined, "the winner nudge should push back toward the last-year anchor"

    # And the nudge reaches the briefings.
    briefing = dashboards.render_briefing("product", conn, date(2026, 5, 4), nudges)
    assert "Planning notes" in briefing
    conn.close()


def test_a_discontinued_sku_is_measured_but_not_counted(tmp_path):
    """The first live run produced bias_ratio 469.7: a SKU forecast at 15,500
    units for February and discontinued on the 2nd. That measures a portfolio
    decision, not a forecast."""
    conn = build_world(tmp_path, "disc.duckdb")
    run_tick(conn, 62, echo_sanity=False)
    month = date(2026, 4, 1)

    actuals = _actual_units(conn, month, date(2026, 5, 1))
    for sku, units in actuals.items():
        _seed_forecast(conn, date(2026, 4, 6), month, sku, max(1, int(units * 0.9)))
    # Kill one line one day into the month, exactly as Product did live.
    conn.execute(
        "UPDATE catalog.skus SET is_active = false, discontinued_date = ? WHERE sku = ?",
        [date(2026, 4, 2), "SKU-0301"],
    )

    calibration.run_calibration(conn, settings(), date(2026, 5, 4))
    row = conn.execute(
        "SELECT excluded_reason, is_in_band, nudge_applied, bias_ratio "
        "FROM ground_truth.forecast_calibration WHERE sku = 'SKU-0301'"
    ).fetchone()
    assert row[0] == calibration.EXCLUDED_DISCONTINUED
    assert row[1] is None, "a row that is not counted cannot be in or out of band"
    assert row[2] is None, "an excluded row must not carry a nudge"
    assert row[3] is not None, "the ratio is still recorded for the auditor"

    # And it is out of the cohort aggregate the nudges are computed from.
    counted = [
        r[0]
        for r in conn.execute(
            "SELECT sku FROM ground_truth.forecast_calibration WHERE excluded_reason IS NULL"
        ).fetchall()
    ]
    assert counted, "the other SKUs should still be measured"
    assert "SKU-0301" not in counted
    conn.close()


def test_a_stocked_out_month_is_scaled_or_excluded(tmp_path):
    """Comparing a forecast against constrained shipments reads a stockout as
    forecast bias. The denominator has to be demand, not what shipped."""
    conn = build_world(tmp_path, "stockout.duckdb")
    run_tick(conn, 62, echo_sanity=False)
    month = date(2026, 4, 1)
    actuals = _actual_units(conn, month, date(2026, 5, 1))
    for sku, units in actuals.items():
        _seed_forecast(conn, date(2026, 4, 6), month, sku, max(1, int(units * 0.9)))

    # Half the month out of stock: too little signal to extrapolate from.
    conn.execute(
        "UPDATE ops.inventory_snapshots SET is_stocked_out = true "
        "WHERE sku = 'SKU-0101' AND sim_date >= ? AND sim_date < ?",
        [date(2026, 4, 1), date(2026, 4, 20)],
    )
    # One day out of stock: fine, but the demand estimate should be scaled up.
    conn.execute(
        "UPDATE ops.inventory_snapshots SET is_stocked_out = true "
        "WHERE sku = 'SKU-0102' AND sim_date = ?",
        [date(2026, 4, 5)],
    )
    calibration.run_calibration(conn, settings(), date(2026, 5, 4))

    starved = conn.execute(
        "SELECT excluded_reason, in_stock_days, measured_days "
        "FROM ground_truth.forecast_calibration WHERE sku = 'SKU-0101'"
    ).fetchone()
    assert starved[0] == calibration.EXCLUDED_SUPPLY_CONSTRAINED
    assert starved[1] < starved[2]

    scaled = conn.execute(
        "SELECT excluded_reason, actual_units, unconstrained_units, in_stock_days, measured_days "
        "FROM ground_truth.forecast_calibration WHERE sku = 'SKU-0102'"
    ).fetchone()
    assert scaled[0] is None, "one lost day should not disqualify the month"
    assert scaled[2] > scaled[1], "demand must be scaled above what shipped"
    assert scaled[2] == round(scaled[1] * scaled[4] / scaled[3])
    conn.close()


def test_established_rows_have_no_band_verdict(tmp_path):
    """`is_in_band = false` on a cohort with no band reads as a failure. It is
    the absence of a band, and the column should say so."""
    conn = build_world(tmp_path, "band.duckdb")
    run_tick(conn, 62, echo_sanity=False)
    month = date(2026, 4, 1)
    for sku, units in _actual_units(conn, month, date(2026, 5, 1)).items():
        _seed_forecast(conn, date(2026, 4, 6), month, sku, max(1, int(units * 0.9)))
    calibration.run_calibration(conn, settings(), date(2026, 5, 4))

    for cohort, low, in_band in conn.execute(
        "SELECT cohort, target_band_low, is_in_band FROM ground_truth.forecast_calibration "
        "WHERE excluded_reason IS NULL"
    ).fetchall():
        if cohort == calibration.ESTABLISHED:
            assert low is None and in_band is None
        else:
            assert low is not None and in_band is not None
    conn.close()


def _actual_units(conn, start: date, end: date) -> dict[str, int]:
    return dict(
        conn.execute(
            """
            SELECT sku, sum(units)::BIGINT FROM (
                SELECT sku, sum(qty) AS units FROM dtc.order_items
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
                UNION ALL
                SELECT sku, sum(qty_shipped) AS units FROM wholesale.wholesale_shipments
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            ) GROUP BY sku
            """,
            [start, end, start, end],
        ).fetchall()
    )


def test_calibration_is_idempotent_and_quiet_without_forecasts(tmp_path):
    conn = build_world(tmp_path, "calib2.duckdb")
    run_tick(conn, 40, echo_sanity=False)
    assert calibration.run_calibration(conn, settings(), date(2026, 4, 6)) == []

    _seed_forecast(conn, date(2026, 3, 2), date(2026, 3, 1), "SKU-0101", 9000)
    calibration.run_calibration(conn, settings(), date(2026, 4, 6))
    calibration.run_calibration(conn, settings(), date(2026, 4, 6))
    assert conn.execute(
        "SELECT count(*) FROM ground_truth.forecast_calibration"
    ).fetchone()[0] == 1
    conn.close()


def test_cohort_classification():
    month = date(2026, 6, 1)
    assert calibration.classify(date(2026, 5, 1), month, 100, 50) == calibration.LAUNCH
    assert calibration.classify(date(2024, 1, 1), month, 100, 50) == calibration.WINNER
    assert calibration.classify(date(2024, 1, 1), month, 40, 50) == calibration.ESTABLISHED
    assert calibration.classify(None, month, 40, 50) == calibration.ESTABLISHED


# ================================================================ the full loop


@pytest.fixture(scope="module")
def agent_run(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("agentrun")
    conn = build_world(tmp, "full.duckdb")
    weekly, monthly = build_hooks(settings(), backend=FakeLLM(full_payloads()))
    result = run_tick(
        conn, 35, on_weekly_agents=weekly, on_monthly_sop=monthly, echo_sanity=False
    )
    yield conn, result
    conn.close()


def test_thirty_five_day_agent_run_is_clean(agent_run):
    conn, result = agent_run
    assert result.days_run == 35
    errors = [f for f in result.findings if f.severity == "error"]
    warnings = [f for f in result.findings if f.severity == "warn"]
    assert errors == [], "\n".join(str(f) for f in errors)
    assert warnings == [], "\n".join(str(f) for f in warnings)

    agent_failures = conn.execute(
        "SELECT message, detail FROM sim.run_log WHERE level = 'WARN' "
        "AND component LIKE 'agents.%'"
    ).fetchall()
    assert agent_failures == [], f"agents failed during the run: {agent_failures}"


def test_agent_run_produced_the_full_paper_trail(agent_run):
    conn, _result = agent_run
    # 5 Mondays x 4 weekly roles + 1 S&OP x 3 monthly roles.
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM ground_truth.decisions), "
        "       (SELECT count(*) FROM comms.memos), "
        "       (SELECT count(*) FROM ground_truth.llm_calls), "
        "       (SELECT count(*) FROM comms.forecasts)"
    ).fetchone()
    assert counts[0] == 23
    assert counts[1] == 23
    assert counts[2] == 23
    assert counts[3] > 0

    # Every decision traces to the call that produced it.
    unlinked = conn.execute(
        "SELECT count(*) FROM ground_truth.decisions d WHERE NOT EXISTS "
        "(SELECT 1 FROM ground_truth.llm_calls c WHERE c.llm_call_id = d.llm_call_id)"
    ).fetchone()[0]
    assert unlinked == 0


def test_agent_levers_reached_the_engine(agent_run):
    conn, _result = agent_run
    # Warehouse asked for two shifts.
    shifts = conn.execute(
        "SELECT DISTINCT shifts FROM ops.warehouse_shifts WHERE sim_date >= ?",
        [START_DATE + timedelta(days=1)],
    ).fetchall()
    assert (2,) in shifts

    # The CEO's refund leniency reached the returns parameters.
    leniency = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'returns.policy_leniency' ORDER BY sim_date DESC LIMIT 1"
    ).fetchone()[0]
    assert abs(float(leniency) - 0.6) < 1e-9


def test_open_to_buy_clears_the_routine_and_escalates_the_rest(agent_run):
    """The shape that makes the table worth auditing: most buys pass silently,
    and any that did not are each a decision someone had to make.

    This run used to breach the monthly budget, and that breach was the only
    exception it ever produced. It was not a company outgrowing its open-to-buy:
    the planner was sizing buys against shelf stock and re-buying inventory that
    was already on the water, which
    :func:`agents.supply_purchasing.clamp_qty` now bounds against the SKU's
    inventory position. A month of genuine replenishment fits inside the budget,
    so a clean run has no exceptions in it. The three gates themselves are pinned
    by name in `test_oversized_buys_become_finance_exceptions` and
    `test_budget_exhaustion_pushes_later_buys_into_exceptions`.
    """
    conn, _result = agent_run
    rows = conn.execute(
        "SELECT request_type, count(*) FROM ops.po_requests GROUP BY 1"
    ).fetchall()
    counts = dict(rows)
    total = sum(counts.values())
    assert total > 0

    cleared = counts.get(otb.WITHIN_OTB, 0) + counts.get(otb.DEMAND_BACKED, 0)
    assert cleared / total > 0.5, (
        f"open-to-buy should clear most routine buys, cleared {cleared} of {total}. "
        "If this fails the thresholds are miscalibrated for the company's economics."
    )
    assert set(counts) <= {
        otb.WITHIN_OTB,
        otb.DEMAND_BACKED,
        otb.RECOVERY_OTB,
        otb.OVER_AUTHORITY,
        otb.OVER_OTB,
        otb.AIR_EXPEDITE,
    }, f"an unrecognised routing appeared: {sorted(counts)}"

    # Nothing that cleared automatically was ever seen by Finance.
    finance_touched_routine = conn.execute(
        "SELECT count(*) FROM ops.po_requests "
        "WHERE request_type IN (?, ?) AND decided_by <> 'otb_auto'",
        [otb.WITHIN_OTB, otb.DEMAND_BACKED],
    ).fetchone()[0]
    assert finance_touched_routine == 0

    # Consumption never ran past the budget it was measured against.
    for (month,) in conn.execute(
        "SELECT DISTINCT date_trunc('month', sim_date)::DATE FROM ops.po_requests"
    ).fetchall():
        position = otb.position(conn, settings(), month)
        assert position.committed <= position.budget + 0.01, (
            f"{month}: committed {position.committed} exceeds budget {position.budget}"
        )


def test_forecasts_are_published_for_the_auditor(agent_run):
    conn, _result = agent_run
    rows = conn.execute(
        "SELECT sku, forecast_month, forecast_units, author_role FROM comms.forecasts "
        "WHERE sku IS NOT NULL ORDER BY sku LIMIT 3"
    ).fetchall()
    assert rows
    for _sku, month, units, author in rows:
        assert month.day == 1
        assert units > 0
        assert author == "product"


# ================================================================ live smoke


@pytest.mark.skipif(
    not os.environ.get("OPENROUTER_API_KEY") or not os.environ.get("SIM_LIVE_TESTS"),
    reason="live OpenRouter call runs only with OPENROUTER_API_KEY and SIM_LIVE_TESTS=1",
)
def test_live_openrouter_call(tmp_path):
    """One cheap real call, to prove the client and the configured slug work."""
    conn = build_world(tmp_path, "live.duckdb")
    live = Settings()
    live.models.marketing = "google/gemini-3-flash-preview"  # mechanics-test slug
    runner = AgentRunner(live)

    plan = runner.call_structured(
        "marketing",
        "smoke_test",
        personas.persona_for("marketing"),
        dashboards.render_briefing("marketing", conn, START_DATE),
        MarketingPlan,
        START_DATE,
        conn,
    )
    assert isinstance(plan, MarketingPlan)
    assert plan.rationale and plan.memo_summary

    tokens = conn.execute(
        "SELECT input_tokens, output_tokens, error FROM ground_truth.llm_calls "
        "ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    assert tokens[2] is None
    assert (tokens[0] or 0) > 0
    conn.close()


@pytest.mark.skipif(
    not os.environ.get("OPENROUTER_API_KEY") or not os.environ.get("SIM_LIVE_TESTS"),
    reason="live OpenRouter call runs only with OPENROUTER_API_KEY and SIM_LIVE_TESTS=1",
)
def test_live_discriminated_union_is_accepted_on_the_wire(tmp_path):
    """The exact combination that failed all 18 DM turns: a `DMWeeklyTurn`
    schema — the only one in the codebase carrying a discriminated union — sent
    to the model the DM actually runs on.

    Two provider limits stack here. `oneOf` is rejected by name, which the
    sanitizer fixes. The union is then still too large for Anthropic to compile
    into a decoding grammar, which no rewrite fixes — so the runner drops
    `response_format` and lets the prompt-stated schema plus Pydantic carry it.
    What this asserts is the outcome: a validated turn, whichever path got there.
    """
    conn = build_world(tmp_path, "live_dm.duckdb")
    live = Settings()
    runner = AgentRunner(live)

    turn = runner.call_structured(
        "dm",
        "smoke_test",
        "You are the market. Reply with a market_commentary and an empty events list.",
        "Week one. The world is quiet; schedule nothing.",
        DMWeeklyTurn,
        START_DATE,
        conn,
    )
    assert isinstance(turn, DMWeeklyTurn)
    assert turn.market_commentary

    # Whatever the provider did with the schema, no attempt may fail on a
    # *validation* error — that would mean the prompt lost the contract.
    errors = [
        row[0]
        for row in conn.execute(
            "SELECT error FROM ground_truth.llm_calls WHERE error IS NOT NULL"
        ).fetchall()
    ]
    assert not [e for e in errors if "validation error" in e], errors
    assert all("oneOf" not in e for e in errors), f"the oneOf rejection is back: {errors}"

    # A second call must not repeat a probe the runner already learned from.
    before = conn.execute("SELECT count(*) FROM ground_truth.llm_calls").fetchone()[0]
    runner.call_structured(
        "dm", "smoke_test", "You are the market.", "Quiet week; schedule nothing.",
        DMWeeklyTurn, START_DATE, conn,
    )
    after = conn.execute("SELECT count(*) FROM ground_truth.llm_calls").fetchone()[0]
    assert after - before == 1, "the second call should skip the rejected format probe"
    conn.close()
