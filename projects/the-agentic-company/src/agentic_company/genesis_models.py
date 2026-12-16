"""Validated company-profile models and deterministic catalog identifiers.

This module owns the contract produced by the genesis interview. It has no
database or simulation dependencies, so profiles can be validated, saved, and
loaded without pulling in the engine.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from agentic_company.engine.params import (
    DEFAULT_SUPPLIER_DEPOSIT_PCT,
    DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS,
)

# The eight departments the engine knows by id. Warehouse and CX are
# load-bearing: their headcount directly sizes throughput.
DEPARTMENT_SLOTS: tuple[tuple[str, str, str, str, float], ...] = (
    ("warehouse", "DEPT-WAREHOUSE", "Warehouse & Fulfillment", "units_per_shift", 190.0),
    ("cx", "DEPT-CX", "Customer Experience", "tickets_per_day", 26.0),
    ("marketing", "DEPT-MARKETING", "Marketing", "campaigns", 2.0),
    ("sales", "DEPT-SALES", "Sales", "accounts", 2.0),
    ("product", "DEPT-PRODUCT", "Product", "dev_slots", 1.5),
    ("supply_chain", "DEPT-SUPPLYCHAIN", "Supply Chain & Planning", "skus_planned", 12.0),
    ("finance", "DEPT-FINANCE", "Finance", "closes", 1.0),
    ("general_admin", "DEPT-GA", "General & Administrative", "n/a", 0.0),
)


class GenesisError(RuntimeError):
    """Genesis could not produce a runnable company."""


class _G(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SkuSpec(_G):
    """One colorway on an existing tool: a new SKU, negligible setup cost."""

    colorway: str = Field(min_length=2, max_length=40)
    unit_cost: float = Field(
        gt=0.5, le=600.0, description="Factory cost per unit, USD, ex-freight."
    )
    wholesale_price: float = Field(
        gt=1.0, le=1500.0, description="Price to retail accounts."
    )
    list_price: float = Field(gt=1.0, le=3000.0, description="DTC retail price.")
    units_per_carton: int = Field(ge=1, le=144)
    cartons_per_pallet: int = Field(ge=4, le=90)
    demand_share: float = Field(
        gt=0.0,
        le=10.0,
        description=(
            "Relative DTC pull of this colorway against every other SKU in the catalog."
        ),
    )

    @model_validator(mode="after")
    def _margins_are_plausible(self) -> SkuSpec:
        if not (self.list_price > self.wholesale_price > self.unit_cost):
            raise ValueError(
                f"{self.colorway}: prices must fall list_price ({self.list_price}) > "
                f"wholesale_price ({self.wholesale_price}) > unit_cost ({self.unit_cost})"
            )
        wholesale_markup = self.wholesale_price / self.unit_cost
        if not 1.4 <= wholesale_markup <= 3.4:
            raise ValueError(
                f"{self.colorway}: wholesale_price / unit_cost is {wholesale_markup:.2f}; "
                "consumer products land between 1.4 and 3.4"
            )
        retail_markup = self.list_price / self.wholesale_price
        if not 1.5 <= retail_markup <= 2.7:
            raise ValueError(
                f"{self.colorway}: list_price / wholesale_price is {retail_markup:.2f}; "
                "retailers mark up between 1.5x and 2.7x"
            )
        return self


class ToolingSpec(_G):
    """The capitalized tool a platform is molded, cut or welded on."""

    description: str = Field(min_length=8, max_length=200)
    cost: float = Field(ge=30_000.0, le=80_000.0)
    useful_life_months: int = Field(ge=36, le=120)
    capitalized_months_ago: int = Field(ge=6, le=84)


class PlatformSpec(_G):
    """A product platform: one tool, one bill of materials, several colorways."""

    name: str = Field(min_length=3, max_length=60)
    category: str = Field(min_length=3, max_length=30)
    description: str = Field(min_length=15, max_length=400)
    supplier_name: str = Field(min_length=2, max_length=60)
    seasonality_profile: str = Field(default="holiday_q4", max_length=30)
    expected_return_rate: float = Field(ge=0.02, le=0.30)
    tooling: ToolingSpec
    skus: list[SkuSpec] = Field(min_length=2, max_length=5)

    @model_validator(mode="after")
    def _checks(self) -> PlatformSpec:
        if "." in self.category:
            raise ValueError("category must not contain a '.' — it is used as a parameter key")
        seen = {sku.colorway.lower() for sku in self.skus}
        if len(seen) != len(self.skus):
            raise ValueError(f"{self.name}: colorway names repeat within the platform")
        return self


class SupplierSpec(_G):
    """An overseas contract manufacturer."""

    name: str = Field(min_length=3, max_length=60)
    country: str = Field(min_length=2, max_length=30)
    specialty: str = Field(min_length=5, max_length=160)
    moq_units: int = Field(ge=200, le=25_000)
    lead_time_days: int = Field(
        ge=20, le=90, description="Production time before the goods ship."
    )
    ocean_transit_days: int = Field(ge=18, le=50)
    air_transit_days: int = Field(ge=3, le=14)
    deposit_pct: float = Field(
        default=DEFAULT_SUPPLIER_DEPOSIT_PCT, ge=0.10, le=0.50
    )
    payment_terms_days: int = Field(
        default=DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS, ge=0, le=120
    )
    quality_score: float = Field(ge=0.60, le=1.0)
    reliability_score: float = Field(ge=0.55, le=1.0)
    relationship_years: float = Field(ge=0.5, le=20.0)

    @model_validator(mode="after")
    def _air_is_faster_than_ocean(self) -> SupplierSpec:
        if self.air_transit_days >= self.ocean_transit_days:
            raise ValueError(f"{self.name}: air transit must be faster than ocean transit")
        return self


class BrandPortfolio(_G):
    """What the first genesis call produces: the brand and what it sells."""

    company_name: str = Field(min_length=3, max_length=60)
    category: str = Field(min_length=3, max_length=60)
    hq_city: str = Field(min_length=2, max_length=60)
    founded_year: int = Field(ge=1950, le=2030)
    brand_voice: str = Field(min_length=40, max_length=600)
    founding_backstory: str = Field(min_length=400, max_length=2500)
    target_annual_revenue: float = Field(ge=15_000_000.0, le=30_000_000.0)
    dtc_revenue_share: float = Field(ge=0.15, le=0.65)
    suppliers: list[SupplierSpec] = Field(min_length=2, max_length=3)
    platforms: list[PlatformSpec] = Field(min_length=4, max_length=8)
    rationale: str = Field(min_length=40)

    @model_validator(mode="after")
    def _portfolio_hangs_together(self) -> BrandPortfolio:
        supplier_names = {s.name for s in self.suppliers}
        if len(supplier_names) != len(self.suppliers):
            raise ValueError("supplier names repeat")
        platform_names = {p.name.lower() for p in self.platforms}
        if len(platform_names) != len(self.platforms):
            raise ValueError("platform names repeat")
        for platform in self.platforms:
            if platform.supplier_name not in supplier_names:
                raise ValueError(
                    f"platform {platform.name!r} names supplier "
                    f"{platform.supplier_name!r}, which is not in the supplier list "
                    f"({sorted(supplier_names)})"
                )
        total_skus = sum(len(p.skus) for p in self.platforms)
        if not 15 <= total_skus <= 25:
            raise ValueError(
                f"the catalog has {total_skus} SKUs; a company this size carries 15 to 25"
            )
        return self

    def sku_specs(self) -> list[tuple[PlatformSpec, SkuSpec]]:
        return [
            (platform, sku)
            for platform in self.platforms
            for sku in platform.skus
        ]


class PlacementSpec(_G):
    """One SKU on one retailer's shelf."""

    sku: str = Field(min_length=3, max_length=20)
    doors: int = Field(ge=25, le=6000)
    weekly_units_per_door: float = Field(ge=0.1, le=10.0)
    price_index: float = Field(
        default=1.0,
        ge=0.80,
        le=1.05,
        description="Multiplier on the SKU's wholesale price for this account.",
    )
    months_on_shelf: int = Field(ge=2, le=72)

    @property
    def weekly_units(self) -> int:
        return max(1, round(self.doors * self.weekly_units_per_door))


class AccountSpec(_G):
    """A large retail account with existing placements."""

    name: str = Field(min_length=3, max_length=60)
    account_type: str = Field(min_length=3, max_length=24)
    payment_terms_days: int = Field(ge=30, le=120)
    fill_rate_requirement: float = Field(ge=0.85, le=0.99)
    chargeback_rate: float = Field(ge=0.005, le=0.08)
    relationship_years: float = Field(ge=0.5, le=25.0)
    placements: list[PlacementSpec] = Field(min_length=3, max_length=18)

    @model_validator(mode="after")
    def _no_duplicate_skus(self) -> AccountSpec:
        seen = {p.sku for p in self.placements}
        if len(seen) != len(self.placements):
            raise ValueError(f"{self.name}: the same SKU is placed twice")
        return self


class DepartmentPlan(_G):
    """Headcount by seat. The engine turns these into throughput and payroll."""

    warehouse: int = Field(ge=8, le=45)
    cx: int = Field(ge=2, le=18)
    marketing: int = Field(ge=2, le=14)
    sales: int = Field(ge=2, le=14)
    product: int = Field(ge=2, le=12)
    supply_chain: int = Field(ge=2, le=12)
    finance: int = Field(ge=1, le=10)
    general_admin: int = Field(ge=1, le=10)
    avg_salary: dict[str, float] = Field(
        default_factory=dict,
        description="Optional per-seat average salary, keyed by the field names above.",
    )

    @model_validator(mode="after")
    def _totals_and_keys(self) -> DepartmentPlan:
        if not 40 <= self.total <= 70:
            raise ValueError(
                f"headcount sums to {self.total}; this company runs 40 to 70 people"
            )
        slots = {slot for slot, *_rest in DEPARTMENT_SLOTS}
        for key, salary in self.avg_salary.items():
            if key not in slots:
                raise ValueError(f"avg_salary key {key!r} is not one of {sorted(slots)}")
            if not 30_000.0 <= salary <= 260_000.0:
                raise ValueError(f"avg_salary[{key}] of {salary} is outside 30k..260k")
        return self

    @property
    def total(self) -> int:
        return sum(getattr(self, slot) for slot, *_rest in DEPARTMENT_SLOTS)

    def headcount(self, slot: str) -> int:
        return int(getattr(self, slot))


class OpeningBalanceSheet(_G):
    """Where the money sits on the morning the history starts."""

    cash: float = Field(ge=250_000.0, le=15_000_000.0)
    revolver_limit: float = Field(ge=0.0, le=20_000_000.0)
    revolver_drawn: float = Field(ge=0.0, le=20_000_000.0)
    term_debt: float = Field(ge=0.0, le=20_000_000.0)
    term_debt_rate: float = Field(ge=0.03, le=0.18)
    term_debt_years_remaining: float = Field(ge=0.5, le=10.0)
    opening_days_of_stock: int = Field(ge=45, le=150)
    lender_name: str = Field(min_length=3, max_length=60)
    covenant_notes: str = Field(min_length=10, max_length=400)

    @model_validator(mode="after")
    def _drawn_within_limit(self) -> OpeningBalanceSheet:
        if self.revolver_drawn > self.revolver_limit:
            raise ValueError(
                f"revolver_drawn ({self.revolver_drawn}) exceeds revolver_limit "
                f"({self.revolver_limit})"
            )
        return self


class CXPolicy(_G):
    return_window_days: int = Field(ge=14, le=365)
    refund_leniency: float = Field(ge=0.0, le=1.0)
    restock_share: float = Field(ge=0.25, le=0.90)
    policy_summary: str = Field(min_length=20, max_length=600)


class CommercialPlan(_G):
    """What the second genesis call produces: the go-to-market and the org."""

    accounts: list[AccountSpec] = Field(min_length=2, max_length=3)
    departments: DepartmentPlan
    balance_sheet: OpeningBalanceSheet
    cx_policy: CXPolicy
    rationale: str = Field(min_length=40)

    @model_validator(mode="after")
    def _account_names_differ(self) -> CommercialPlan:
        if len({a.name for a in self.accounts}) != len(self.accounts):
            raise ValueError("account names repeat")
        return self


class GenesisProfile(_G):
    """The complete generated company, as saved and replayed by `--profile-file`."""

    portfolio: BrandPortfolio
    commercial: CommercialPlan

    def implied_wholesale_revenue(self, prices: dict[str, float]) -> float:
        """Annualized wholesale revenue the placements imply, at list terms."""
        total = 0.0
        for account in self.commercial.accounts:
            for placement in account.placements:
                price = prices.get(placement.sku, 0.0) * placement.price_index
                total += placement.weekly_units * 52.0 * price
        return total


class CompanyProfile(_G):
    """Resolved company state consumed by parameters and configuration."""

    brand: str
    category: str
    hq_city: str
    founded_year: int
    brand_voice: str
    backstory: str
    sim_start_date: date | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    purchasing: dict[str, float] = Field(default_factory=dict)
    scale: dict[str, float] = Field(default_factory=dict)
    genesis: dict[str, Any] = Field(default_factory=dict)

    def to_state(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    @property
    def profile(self) -> GenesisProfile:
        return GenesisProfile.model_validate(self.genesis)


@dataclass(frozen=True)
class CatalogProduct:
    product_id: str
    tooling_id: str
    platform_id: str
    supplier_id: str
    spec: PlatformSpec


@dataclass(frozen=True)
class CatalogSku:
    sku: str
    product_id: str
    supplier_id: str
    platform: PlatformSpec
    spec: SkuSpec


@dataclass(frozen=True)
class Catalog:
    suppliers: dict[str, str]
    products: list[CatalogProduct]
    skus: list[CatalogSku]

    def by_sku(self) -> dict[str, CatalogSku]:
        return {row.sku: row for row in self.skus}

    def wholesale_prices(self) -> dict[str, float]:
        return {row.sku: row.spec.wholesale_price for row in self.skus}


def assign_ids(portfolio: BrandPortfolio) -> Catalog:
    """Give generated names deterministic synthetic database identifiers."""
    suppliers = {
        supplier.name: f"SUP-{i:03d}"
        for i, supplier in enumerate(portfolio.suppliers, start=1)
    }
    products: list[CatalogProduct] = []
    skus: list[CatalogSku] = []
    for p_index, platform in enumerate(portfolio.platforms, start=1):
        product_id = f"PRD-{p_index:03d}"
        products.append(
            CatalogProduct(
                product_id=product_id,
                tooling_id=f"TOOL-{p_index:03d}",
                platform_id=f"PLT-{_slug(platform.name)}",
                supplier_id=suppliers[platform.supplier_name],
                spec=platform,
            )
        )
        for s_index, sku_spec in enumerate(platform.skus, start=1):
            skus.append(
                CatalogSku(
                    sku=f"SKU-{p_index:02d}{s_index:02d}",
                    product_id=product_id,
                    supplier_id=suppliers[platform.supplier_name],
                    platform=platform,
                    spec=sku_spec,
                )
            )
    return Catalog(suppliers=suppliers, products=products, skus=skus)


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").upper()
    return cleaned[:18] or "PLATFORM"


def load_profile_file(path: str) -> GenesisProfile:
    with open(path, encoding="utf-8") as fh:
        return GenesisProfile.model_validate(json.load(fh))


def save_profile_file(profile: GenesisProfile, path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(profile.model_dump(mode="json"), fh, indent=2)
        fh.write("\n")


__all__ = [
    "DEPARTMENT_SLOTS",
    "AccountSpec",
    "BrandPortfolio",
    "CXPolicy",
    "Catalog",
    "CatalogProduct",
    "CatalogSku",
    "CommercialPlan",
    "CompanyProfile",
    "DepartmentPlan",
    "GenesisError",
    "GenesisProfile",
    "OpeningBalanceSheet",
    "PlacementSpec",
    "PlatformSpec",
    "SkuSpec",
    "SupplierSpec",
    "ToolingSpec",
    "assign_ids",
    "load_profile_file",
    "save_profile_file",
]
