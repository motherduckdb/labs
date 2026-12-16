from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Verified against OpenRouter's live catalog on 2026-07-29 and against a clean
# weekly decision cycle on 2026-06-08. Luna advertises structured response
# support and produced valid typed decisions for every live role. The department
# roles run at low effort; the CEO and DM stay high because they arbitrate and
# build the world.
DEFAULT_MODEL = "openai/gpt-5.6-luna"
FLAGSHIP_MODEL = DEFAULT_MODEL
DEFAULT_REASONING_EFFORT = "low"
FLAGSHIP_REASONING_EFFORT = "high"
MODEL_ROLES = frozenset(
    {
        "ceo",
        "sales",
        "product",
        "marketing",
        "supply_chain",
        "warehouse",
        "finance",
        "dm",
    }
)


def _default_reasoning() -> dict[
    str,
    Literal["none", "minimal", "low", "medium", "high", "max"],
]:
    return {
        "ceo": FLAGSHIP_REASONING_EFFORT,
        "sales": DEFAULT_REASONING_EFFORT,
        "product": DEFAULT_REASONING_EFFORT,
        "marketing": DEFAULT_REASONING_EFFORT,
        "supply_chain": DEFAULT_REASONING_EFFORT,
        "warehouse": DEFAULT_REASONING_EFFORT,
        "finance": DEFAULT_REASONING_EFFORT,
        "dm": FLAGSHIP_REASONING_EFFORT,
    }


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PacingSettings(_Base):
    days_per_tick: int = Field(default=1, ge=1, le=365)


class OpenRouterSettings(_Base):
    base_url: str = "https://openrouter.ai/api/v1"
    api_key_env: str = "OPENROUTER_API_KEY"


class ModelSettings(_Base):
    """OpenRouter model slugs per agent role.

    Opaque strings to the client wrapper — the slug is whatever OpenRouter
    accepts. `agents.base.verify_model_slugs` re-checks them against the live
    catalog.
    """

    ceo: str = FLAGSHIP_MODEL
    sales: str = DEFAULT_MODEL
    product: str = DEFAULT_MODEL
    marketing: str = DEFAULT_MODEL
    supply_chain: str = DEFAULT_MODEL
    warehouse: str = DEFAULT_MODEL
    finance: str = DEFAULT_MODEL
    dm: str = FLAGSHIP_MODEL
    reasoning: dict[str, Literal["none", "minimal", "low", "medium", "high", "max"]] = Field(
        default_factory=_default_reasoning
    )

    @field_validator("reasoning")
    @classmethod
    def reasoning_roles_are_known(
        cls,
        value: dict[
            str,
            Literal["none", "minimal", "low", "medium", "high", "max"],
        ],
    ) -> dict[
        str,
        Literal["none", "minimal", "low", "medium", "high", "max"],
    ]:
        unknown = sorted(set(value) - MODEL_ROLES)
        if unknown:
            raise ValueError(
                "reasoning contains unknown agent role(s): "
                + ", ".join(unknown)
            )
        return {**_default_reasoning(), **value}

    def for_role(self, role: str) -> str:
        slug = getattr(self, role, None)
        if slug is None:
            raise KeyError(f"no model configured for agent role {role!r}")
        return slug

    def reasoning_for(self, role: str) -> str:
        return self.reasoning.get(role, DEFAULT_REASONING_EFFORT)


class AgentSettings(_Base):
    """The company agent layer — off by default so `sim tick` stays rules-only."""

    enabled: bool = False
    max_attempts: int = Field(default=3, ge=1, le=6)
    # Independent draft calls are bounded so a cadence cannot overwhelm the
    # provider or the local process. Set to 1 for the historical serial path.
    max_parallel_calls: int = Field(default=3, ge=1, le=8)
    max_output_tokens: int = Field(default=8000, ge=256, le=64_000)
    request_timeout_s: float = Field(default=180.0, gt=0)
    # What an agent-phase failure does to the run.
    #
    #   halt     stop the line. The day is rolled back, `sim tick` exits
    #            non-zero naming the role and the cause, and the run resumes
    #            from that same day once the problem is fixed.
    #   degrade  log a warning and carry on with the previous period's levers.
    #
    # `halt` is the default because the alternative is worse than it looks: a
    # degraded day is indistinguishable from a healthy one in the published
    # data. A silent DM means the world simply stops having weather, and the
    # only trace is a warning nobody reads. Keep `degrade` for local
    # experiments where finishing the run matters more than trusting it.
    on_error: Literal["halt", "degrade"] = "halt"
    # Stream each LLM call's prompt and reply to stderr as it happens. Set by
    # `sim genesis --verbose` / `sim tick --verbose`; console-only, so it never
    # touches the run or the published data.
    verbose: bool = False


class MotherDuckSettings(_Base):
    database: str = "agentic_company"


class PurchasingSettings(_Base):
    """Open-to-buy: the budget Supply Chain spends without asking, and the three
    thresholds that send a buy back to Finance anyway.

    The defaults are calibrated against what this company actually buys. A
    90-day rules-only run of the reference company cuts purchase orders with a
    median of ~$286k and a 90th percentile of ~$651k, on roughly $1.4M of
    replenishment a month. Thresholds have to sit above that distribution or
    every routine replenishment becomes an exception and the budget stops being
    a budget — which is the failure mode these numbers are chosen to avoid.

    A genesis-generated company buys something else entirely, so `genesis.py`
    re-derives all four from its own catalog and supplier terms and stores them
    in `sim.state.company_profile`. `apply_company_profile` below is what folds
    them back over these defaults before the agent layer runs.
    """

    # Standing monthly inventory budget, landed cost, used until Finance sets
    # one. Sized to cover a normal replenishment month with headroom while still
    # binding during a pipeline-fill surge.
    default_monthly_otb: float = Field(default=2_500_000.0, ge=0.0)
    # Delegated authority: a single PO above this needs a Finance ruling however
    # much budget is left. Set near the 90th percentile of routine buys, so
    # roughly one buy in ten is escalated.
    po_authority_limit: float = Field(default=750_000.0, ge=0.0)
    # Air freight above this much premium is a cash decision, not a planning
    # one. At ~$4.30/unit this catches expedites beyond ~11,600 units.
    air_expedite_limit: float = Field(default=50_000.0, ge=0.0)
    # An exception this far above the authority limit stops being a Finance
    # question and becomes a CEO one at the next S&OP.
    board_escalation_multiple: float = Field(default=3.0, ge=1.0)
    # An approval is a point-in-time decision, not a permanent option on the
    # company's cash. Automatic requests age faster because the replenishment
    # policy can recompute them every day from current inventory and demand.
    request_max_age_days: int = Field(default=45, ge=1, le=365)
    auto_request_max_age_days: int = Field(default=14, ge=1, le=90)
    # Universal release-time exposure gate. It is deliberately independent of
    # who approved a request: policy, Finance, and legacy approvals all pass
    # through the same current-state check before a deposit can leave cash.
    exposure_revenue_multiple: float = Field(default=12.0, gt=0.0, le=12.0)
    exposure_horizon_days: int = Field(default=30, ge=30, le=365)
    exposure_override_tolerance: float = Field(default=0.05, ge=0.0, le=0.25)
    # Whether the monthly envelope refuses a buy or merely reports one.
    #
    # "binding" is the control described above: an over-budget buy goes back to
    # Finance and the release gate refuses it. "advisory" keeps the same
    # arithmetic but stops it saying no — demand drives buying, and the only
    # things that refuse a purchase are the deposit affordability check and the
    # aggregate exposure ceiling, both of which are questions about cash rather
    # than about a number Finance chose. That moves Finance's job from sizing a
    # budget to funding the pipeline the company has already committed to, which
    # is the failure this mode exists to expose: a $100k open-to-buy starving a
    # company whose demand was booming is a Finance error the binding mode hides
    # behind a policy rejection.
    otb_mode: Literal["binding", "advisory"] = "binding"


class BiasSettings(_Base):
    winners_low: float = Field(default=0.85, gt=0)
    winners_high: float = Field(default=0.95, gt=0)
    launches_low: float = Field(default=1.2, gt=0)
    launches_high: float = Field(default=1.6, gt=0)


class DbSettings(_Base):
    path: str = "data/company.duckdb"


class CheckpointSettings(_Base):
    """Short-lived snapshots taken before agent days for recent debugging.

    A checkpoint is only worth taking on a day the agents actually decide
    something — that is where a timeline can diverge — which is roughly 52 days
    a sim-year rather than 365. Only the two newest checkpoints in a run are
    retained, so arbitrary historical branching is intentionally unavailable.
    """

    enabled: bool = True
    root: str = "runs/checkpoints"
    # Debugging retention defaults to two and is capped at two by the pruner,
    # including when an older config still requests a larger window. No date,
    # including a month start, receives a retention exemption.
    keep_last: int = Field(default=2, ge=1)
    # Where `sim branch` writes. `{name}` is substituted with the branch name.
    branch_path: str = "data/branch-{name}.duckdb"


class Settings(_Base):
    seed: int = 20260727
    pacing: PacingSettings = Field(default_factory=PacingSettings)
    openrouter: OpenRouterSettings = Field(default_factory=OpenRouterSettings)
    models: ModelSettings = Field(default_factory=ModelSettings)
    agents: AgentSettings = Field(default_factory=AgentSettings)
    motherduck: MotherDuckSettings = Field(default_factory=MotherDuckSettings)
    purchasing: PurchasingSettings = Field(default_factory=PurchasingSettings)
    bias: BiasSettings = Field(default_factory=BiasSettings)
    db: DbSettings = Field(default_factory=DbSettings)
    checkpoints: CheckpointSettings = Field(default_factory=CheckpointSettings)


def runtime_config_fingerprint(settings: Settings) -> str:
    """Hash effective simulation settings without host-specific destinations.

    The fingerprint is an audit signal, not a lock. It deliberately excludes
    the target database, publishing destination, console verbosity, and path
    names while retaining model/reasoning, economics, provider, agent policy,
    and checkpoint behavior.
    """
    payload = settings.model_dump(mode="json")
    payload.pop("seed", None)  # the timeline's persisted seed is authoritative
    payload.pop("db", None)
    payload.pop("motherduck", None)
    payload.pop("pacing", None)
    payload["agents"].pop("verbose", None)
    payload["checkpoints"].pop("root", None)
    payload["checkpoints"].pop("branch_path", None)
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def load_settings(path: str | Path = "config.toml") -> Settings:
    p = Path(path)
    if not p.exists():
        return Settings()
    with p.open("rb") as fh:
        return Settings.model_validate(tomllib.load(fh))


def with_db_path(settings: Settings, path: str | Path | None) -> Settings:
    """Point `settings` at a different database file.

    This is how `--db` works, and it is why every command takes the path through
    `Settings` rather than reading `settings.db.path` directly: a branch is just
    another database file, so anything that can run against the main timeline
    can run against a branch without knowing branches exist.
    """
    if path is None:
        return settings
    return settings.model_copy(update={"db": DbSettings(path=str(path))})


def apply_company_profile(
    settings: Settings, company_profile: Mapping[str, Any] | None
) -> Settings:
    """Layer the genesis company's derived settings over the file defaults.

    Genesis measures the company it invented — what a routine purchase order
    costs, what a month of goods costs — and writes the resulting thresholds
    into `sim.state.company_profile['purchasing']`. Those numbers describe the
    world the agents are actually operating in, so they win over `config.toml`,
    which was calibrated against the fixture company and knows nothing about
    this one.

    Returns a copy; the caller's `settings` is left alone. A run with no genesis
    profile (a fixture world, a bare `sim init`) gets its settings back
    unchanged.
    """
    if not company_profile:
        return settings
    overrides = company_profile.get("purchasing") or {}
    if not overrides:
        return settings
    known = set(PurchasingSettings.model_fields)
    # Genesis derives thresholds, never policy modes, so a non-numeric override
    # is a malformed profile rather than something to coerce.
    filtered = {
        k: float(v)
        for k, v in overrides.items()
        if k in known and isinstance(v, (int, float)) and not isinstance(v, bool)
    }
    if not filtered:
        return settings
    return settings.model_copy(
        update={
            "purchasing": settings.purchasing.model_copy(update=filtered),
        }
    )
