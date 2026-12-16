"""Failure boundary for deterministic department decision appliers."""

from __future__ import annotations

from datetime import date
from typing import Any, Callable

from agentic_company.agents.base import LineStopped


def apply_or_stop(
    sim_date: date,
    role: str,
    purpose: str,
    action: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Translate deterministic application failures into resumable line stops."""
    try:
        return action(*args, **kwargs)
    except LineStopped:
        raise
    except Exception as exc:
        raise LineStopped(sim_date, role, purpose, exc) from exc


__all__ = ["apply_or_stop"]
