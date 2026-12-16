"""Public compatibility facade for role-owned briefing modules.

Each role's template and queries live together in ``dashboard_<role>.py``.
Keeping this facade means callers can continue importing ``dashboards`` and
using the established ``render_briefing`` and ``render_*`` API.
"""

from agentic_company.agents.base import ROLES
from agentic_company.agents.calibration import LAUNCH_WINDOW_DAYS
from agentic_company.agents.dashboard_ceo import render_ceo
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.agents.dashboard_marketing import render_marketing
from agentic_company.agents.dashboard_product import render_product
from agentic_company.agents.dashboard_registry import RENDERERS, render_briefing
from agentic_company.agents.dashboard_sales import render_sales
from agentic_company.agents.dashboard_supply_chain import render_supply_chain
from agentic_company.agents.dashboard_warehouse import render_warehouse

__all__ = [
    "LAUNCH_WINDOW_DAYS",
    "RENDERERS",
    "ROLES",
    "render_briefing",
    "render_ceo",
    "render_finance",
    "render_marketing",
    "render_product",
    "render_sales",
    "render_supply_chain",
    "render_warehouse",
]
