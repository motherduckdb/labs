"""Result and draft types shared by the department cadence modules."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from pydantic import BaseModel


@dataclass
class AgentPhaseResult:
    sim_date: date
    ran: list[str]
    failed: list[str]

    @property
    def ok(self) -> bool:
        return not self.failed


@dataclass
class Draft:
    """A typed role draft held until coordinated checks have completed."""

    role: str
    purpose: str
    response_model: type[BaseModel]
    decision: BaseModel | None
    decision_suffix: str | None = None
    write_memo: bool = True
