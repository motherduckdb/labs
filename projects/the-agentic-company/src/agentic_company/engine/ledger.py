"""Chart of accounts and the double-entry posting helper.

Every economic event in the simulation goes through `Ledger.post`. Journals are
balanced *in cents* before they are buffered: amounts are rounded on the way in
and the residual is absorbed by the largest line, so `sum(debit) == sum(credit)`
holds exactly for every journal and therefore for every day. The sanity suite
re-checks it against the database rather than trusting this invariant.

Cash movements additionally declare a `cash_bucket`, which is what
`finance.cash_daily` is built from — that way the cash statement is derived from
the same postings as the P&L instead of being accumulated separately.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import duckdb

from agentic_company.db.bulk import insert_rows

# code -> (name, type). `type` drives the P&L / balance-sheet rollups.
ACCOUNTS: dict[str, tuple[str, str]] = {
    "1000": ("Cash", "asset"),
    "1100": ("Accounts Receivable", "asset"),
    "1200": ("Inventory", "asset"),
    "1250": ("Inventory In Transit", "asset"),
    "1300": ("Supplier Deposits", "asset"),
    "1500": ("Tooling & Equipment", "asset"),
    "1590": ("Accumulated Depreciation", "contra_asset"),
    "2000": ("Accounts Payable", "liability"),
    "2100": ("Accrued Payroll", "liability"),
    "2150": ("Customer Advances", "liability"),
    "2200": ("Sales Tax Payable", "liability"),
    "2300": ("Accrued Interest", "liability"),
    "2500": ("Long-Term Debt", "liability"),
    "2510": ("Revolving Credit Line", "liability"),
    "3000": ("Common Stock", "equity"),
    "3100": ("Retained Earnings", "equity"),
    "4000": ("DTC Revenue", "revenue"),
    "4100": ("Wholesale Revenue", "revenue"),
    "4150": ("Shipping Revenue", "revenue"),
    "4200": ("Discounts", "contra_revenue"),
    "4300": ("Returns & Allowances", "contra_revenue"),
    "5000": ("Cost of Goods Sold", "cogs"),
    "5100": ("Inventory Shrinkage", "cogs"),
    "6000": ("Marketing Expense", "opex"),
    "6100": ("Payroll Expense", "opex"),
    "6200": ("Warehouse Labor", "opex"),
    "6250": ("Warehouse Occupancy", "opex"),
    "6300": ("Outbound Freight", "opex"),
    "6310": ("Inbound Freight - Ocean", "opex"),
    "6311": ("Inbound Freight - Air", "opex"),
    "6320": ("Demurrage", "opex"),
    # A recovered cost is not income. Crediting it here keeps it inside the
    # EBITDA bridge, against the expense it reverses.
    "6321": ("Freight & Demurrage Recoveries", "contra_opex"),
    "6400": ("Retailer Chargebacks", "opex"),
    "6500": ("Payment Processing", "opex"),
    "6600": ("General & Administrative", "opex"),
    "7000": ("Depreciation", "depreciation"),
    "7100": ("Interest Expense", "interest"),
    # Below-the-line income, split by origin so a spike is decomposable rather
    # than one opaque "Other Income" number the auditor cannot attribute.
    "8000": ("Other Income", "other_income"),
    "8100": ("Grant Income", "other_income"),
    "8200": ("Settlement Income", "other_income"),
    "8300": ("One-Time Order Income", "other_income"),
}

CASH = "1000"

# `cash_out_ap` is reserved for payments of `finance.ap_bills`, so it
# reconciles against `finance.ap_payments`. Costs paid directly with no bill
# behind them go to `cash_out_opex` (or `cash_out_tax` for remitted sales tax),
# and DM windfalls to `cash_in_windfall` — `cash_in_financing` is only facility
# fundings and draws.
CASH_BUCKETS = (
    "cash_in_dtc",
    "cash_in_inventory_liquidation",
    "cash_in_wholesale_ar",
    "cash_in_financing",
    "cash_in_windfall",
    "cash_out_ap",
    "cash_out_opex",
    "cash_out_tax",
    "cash_out_payroll",
    "cash_out_marketing",
    "cash_out_deposits",
    "cash_out_debt_service",
    "cash_out_capex",
)


def cents(amount: float) -> float:
    return round(amount + 0.0, 2)


@dataclass
class Ledger:
    """Buffers one day of journal lines, then bulk-inserts them."""

    sim_date: date
    _lines: list[tuple] = field(default_factory=list)
    _seq: int = 0
    cash_flow: dict[str, float] = field(default_factory=lambda: dict.fromkeys(CASH_BUCKETS, 0.0))
    cash_delta: float = 0.0

    def post(
        self,
        journal_kind: str,
        lines: list[tuple[str, float]],
        *,
        memo: str = "",
        ref_type: str | None = None,
        ref_id: str | None = None,
        cash_bucket: str | None = None,
        causation_type: str | None = None,
        causation_id: str | None = None,
        correlation_id: str | None = None,
    ) -> str:
        """Post one balanced journal. `lines` are (account_code, amount); a
        positive amount is a debit, negative a credit. `ref_type`/`ref_id`
        identify the owning business document; the optional causal fields name
        the command, policy, physical event, or schedule that produced it."""
        rounded = [(code, cents(amount)) for code, amount in lines if cents(amount) != 0.0]
        if not rounded:
            return ""

        residual = cents(sum(amount for _, amount in rounded))
        if residual != 0.0:
            # Absorb sub-cent rounding into the largest line so the journal
            # balances exactly; anything bigger is a caller bug.
            if abs(residual) > 0.05 * len(rounded) + 0.02:
                raise ValueError(
                    f"unbalanced journal {journal_kind!r} on {self.sim_date}: "
                    f"residual {residual}, lines {rounded}"
                )
            idx = max(range(len(rounded)), key=lambda i: abs(rounded[i][1]))
            code, amount = rounded[idx]
            rounded[idx] = (code, cents(amount - residual))

        self._seq += 1
        journal_id = f"J-{self.sim_date:%Y%m%d}-{self._seq:05d}"

        for i, (code, amount) in enumerate(rounded):
            name, acct_type = ACCOUNTS.get(code, (code, "unknown"))
            self._lines.append(
                (
                    f"{journal_id}-{i:02d}",
                    self.sim_date,
                    journal_id,
                    code,
                    name,
                    acct_type,
                    cents(amount) if amount > 0 else 0.0,
                    cents(-amount) if amount < 0 else 0.0,
                    memo or journal_kind,
                    ref_type or journal_kind,
                    ref_id,
                    causation_type,
                    causation_id,
                    correlation_id,
                )
            )
            if code == CASH:
                self.cash_delta += amount
                if cash_bucket:
                    if cash_bucket not in self.cash_flow:
                        raise ValueError(f"unknown cash bucket {cash_bucket!r}")
                    self.cash_flow[cash_bucket] += amount
                elif abs(amount) > 0.005:
                    raise ValueError(
                        f"cash-touching journal {journal_kind!r} needs a cash_bucket"
                    )
        return journal_id

    @property
    def line_count(self) -> int:
        return len(self._lines)

    def pending_reference_ids(self, ref_type: str) -> frozenset[str]:
        """Business documents already represented in the buffered journal."""
        return frozenset(
            str(line[10])
            for line in self._lines
            if line[9] == ref_type and line[10] is not None
        )

    def flush(self, conn: duckdb.DuckDBPyConnection) -> int:
        if not self._lines:
            return 0
        insert_rows(
            conn,
            "finance.gl_entries",
            [
                "entry_id", "sim_date", "journal_id", "account_code", "account_name",
                "account_type", "debit", "credit", "memo", "ref_type", "ref_id",
                "causation_type", "causation_id", "correlation_id",
            ],
            self._lines,
        )
        n = len(self._lines)
        self._lines.clear()
        return n
