"""Typed exception dispositions for cross-department capacity constraints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _CapacitySchema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CEOExceptionDisposition(_CapacitySchema):
    """Auditable handling when back-office overload cannot be hired away."""

    category: Literal["backoffice_overload"]
    subject: str = Field(
        min_length=1,
        max_length=120,
        description="Exact department_id from the CEO briefing.",
    )
    disposition: Literal["adapted", "escalated", "accepted_failure"]
    explanation: str = Field(
        min_length=1,
        max_length=1000,
        description=(
            "What changed in the operating response, why the overload is "
            "escalated, or why failure is explicitly accepted after a "
            "headcount rejection. This audit field does not open a requisition."
        ),
    )


class FinanceExceptionDisposition(_CapacitySchema):
    """Auditable handling when no same-cadence cash action clears a hold."""

    category: Literal[
        "supplier_credit_hold",
        "aggregate_exposure_breach",
        "otb_below_moq_with_stockouts",
    ]
    subject: str = Field(
        min_length=1,
        max_length=120,
        description="Exact supplier, SKU, or purchase-request id from the briefing.",
    )
    disposition: Literal["adapted", "escalated", "accepted_failure"]
    explanation: str = Field(
        min_length=1,
        max_length=1000,
        description=(
            "What changed in Finance's response, why the hold is escalated, or "
            "why failure is explicitly accepted. This audit field does not pay "
            "a bill or release a purchase; do not claim that it does."
        ),
    )


__all__ = ["CEOExceptionDisposition", "FinanceExceptionDisposition"]
