from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path

import typer
from dotenv import load_dotenv

from agentic_company.config import (
    apply_company_profile,
    load_settings,
    runtime_config_fingerprint,
    with_db_path,
)

load_dotenv()
from agentic_company.db.migrate import init_db
from agentic_company.engine.simtime import month_start
from agentic_company.state import append_run_log, init_state, read_state, write_state

app = typer.Typer(
    name="sim",
    help="The Agentic Company — turn-based business simulation.",
    no_args_is_help=True,
    add_completion=False,
)

# Every command that operates on an existing run takes this, because a branch is
# just another database file: `--db data/branch-what-if.duckdb` runs the same
# command against a different timeline. Declared once so the help text and the
# default stay identical across commands.
DB_OPTION = typer.Option(
    None,
    "--db",
    help="Database file to operate on. Overrides [db].path — this is how you "
         "target a branch created by `sim branch`.",
)

VERBOSE_OPTION = typer.Option(
    False,
    "--verbose",
    "-v",
    help="Stream every LLM call's prompt and reply to stderr as it happens. "
         "The same conversation is always recorded in ground_truth.llm_calls.",
)

LEADERSHIP_OPTION = typer.Option(
    False,
    "--leadership",
    help="Stream committed CEO commentary and Board responses in full.",
)


def _with_verbose(settings, verbose: bool):
    if not verbose:
        return settings
    return settings.model_copy(
        update={"agents": settings.agents.model_copy(update={"verbose": True})}
    )


_RUNTIME_CONFIG_FINGERPRINT_KEY = "_runtime_config_fingerprint"


def _audit_runtime_config(conn, state, settings):
    """Persist effective config identity and warn when a resumed run changes it.

    Diagnostic changes are intentionally allowed. The warning makes the
    boundary visible in both the terminal and durable run log; the new
    fingerprint becomes the baseline for the next invocation and is inherited
    by checkpoint branches through ``company_profile``.
    """
    current = runtime_config_fingerprint(settings)
    previous = state.company_profile.get(_RUNTIME_CONFIG_FINGERPRINT_KEY)
    if previous == current:
        return state
    profile = dict(state.company_profile)
    profile[_RUNTIME_CONFIG_FINGERPRINT_KEY] = current
    updated = write_state(conn, company_profile=profile)
    if previous:
        message = (
            "runtime configuration changed since the prior tick; "
            "continuing with the current settings"
        )
        append_run_log(
            conn,
            state.sim_date,
            "WARN",
            "cli.tick",
            message,
            {
                "previous_fingerprint": previous,
                "current_fingerprint": current,
            },
        )
        typer.echo(f"Warning: {message}.")
    return updated


@app.command()
def init(
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    start_date: str = typer.Option(
        "2026-01-01", help="Opening sim_date, ISO format."
    ),
) -> None:
    """Create the DuckDB file, apply the schema, and seed sim.state."""
    settings = load_settings(config)
    db_path = Path(settings.db.path)
    conn = init_db(db_path)
    try:
        existing = read_state(conn)
        if existing is None:
            state = init_state(conn, date.fromisoformat(start_date), settings.seed)
        else:
            state = existing
            typer.echo("sim.state already seeded — leaving it untouched.")
        schema_count = conn.execute(
            "SELECT count(DISTINCT schema_name) FROM duckdb_tables()"
        ).fetchone()[0]
        table_count = conn.execute("SELECT count(*) FROM duckdb_tables()").fetchone()[0]
    finally:
        conn.close()

    typer.echo(f"Initialized {db_path} — {table_count} tables across {schema_count} schemas.")
    typer.echo(f"sim_date={state.sim_date}  seed={state.seed}  phase={state.phase}")
    typer.echo("")
    typer.echo("Next steps:")
    typer.echo(f"  1. export {settings.openrouter.api_key_env}=...  (agent LLM calls)")
    typer.echo("  2. export motherduck_token=...          (publishing)")
    typer.echo("  3. uv run sim genesis                   (invent the company + backfill)")
    typer.echo("  4. uv run sim tick --days 1")


@app.command()
def genesis(
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    start_date: str = typer.Option(
        None,
        help=(
            "First day the live simulation will run. Defaults to 2026-01-01 "
            "for every new company."
        ),
    ),
    history_days: int = typer.Option(
        None, help="Days of history to backfill. Defaults to 540 (18 months)."
    ),
    profile_file: Path = typer.Option(
        None,
        "--profile-file",
        help="Replay a saved GenesisProfile JSON instead of calling the model.",
    ),
    save_profile: Path = typer.Option(
        None,
        "--save-profile",
        help="Write the generated GenesisProfile to this path, for reproducible reruns.",
    ),
    verbose: bool = VERBOSE_OPTION,
) -> None:
    """Invent the company, seed it, and backfill 18 months of history.

    This overwrites any simulation output already in the database — genesis is
    a rewind to before day one, not an addition to an existing run.
    """
    from agentic_company.genesis import (
        HISTORY_DAYS,
        GenesisError,
        load_profile_file,
        run_genesis,
        save_profile_file,
    )

    settings = _with_verbose(load_settings(config), verbose)
    profile = load_profile_file(str(profile_file)) if profile_file else None
    if profile is None and not os.environ.get(settings.openrouter.api_key_env):
        typer.echo(
            f"{settings.openrouter.api_key_env} is not set — genesis needs it to invent "
            "the company."
        )
        typer.echo("  Or pass --profile-file to replay a saved GenesisProfile.")
        raise typer.Exit(code=1)

    conn = init_db(Path(settings.db.path))
    try:
        try:
            result = run_genesis(
                conn,
                settings,
                profile=profile,
                start_date=date.fromisoformat(start_date) if start_date else None,
                history_days=HISTORY_DAYS if history_days is None else history_days,
                progress=typer.echo,
            )
        except GenesisError as exc:
            typer.echo(f"Genesis failed: {exc}")
            raise typer.Exit(code=1) from None

        if save_profile:
            save_profile_file(result.company.profile, str(save_profile))

        _echo_genesis_summary(conn, result)
    finally:
        conn.close()

    if save_profile:
        typer.echo(f"Saved the profile to {save_profile}.")
    typer.echo("")
    typer.echo(f"Next: uv run sim tick --days 7   (live from {result.live_from})")


def _echo_genesis_summary(conn, result) -> None:
    company = result.company
    typer.echo("")
    typer.echo(f"{company.brand} — {company.category}, {company.hq_city}, "
               f"founded {company.founded_year}")
    typer.echo("")
    typer.echo(f"  SKUs                  {result.seed_report.sku_count}")
    typer.echo(f"  Placements            {result.seed_report.placement_count}")
    typer.echo(f"  Headcount             {result.seed_report.headcount}")
    typer.echo(f"  Opening inventory    ${result.seed_report.inventory_value:>14,.0f}")
    typer.echo(f"  Opening equity       ${result.seed_report.opening_equity:>14,.0f}")
    typer.echo("")
    typer.echo("Derived purchasing thresholds")
    for key, value in company.purchasing.items():
        typer.echo(f"  {key:<24} {value:>14,.0f}")

    if result.tick is None:
        return
    row = conn.execute(
        "SELECT coalesce(sum(dtc_revenue), 0), coalesce(sum(wholesale_revenue), 0), "
        "       coalesce(sum(net_income), 0) FROM finance.pnl_daily"
    ).fetchone()
    cash = conn.execute(
        "SELECT closing_cash, credit_line_drawn FROM finance.cash_daily "
        "ORDER BY sim_date DESC LIMIT 1"
    ).fetchone()
    years = result.history_days / 365.0
    typer.echo("")
    typer.echo(f"History {result.first_history_date} .. {result.live_from - timedelta(days=1)}")
    typer.echo(f"  DTC revenue          ${float(row[0]):>14,.0f}")
    typer.echo(f"  Wholesale revenue    ${float(row[1]):>14,.0f}")
    typer.echo(f"  Net income           ${float(row[2]):>14,.0f}")
    if years > 0:
        typer.echo(f"  Annualized revenue   ${(float(row[0]) + float(row[1])) / years:>14,.0f}")
    if cash:
        typer.echo(f"  Closing cash         ${float(cash[0]):>14,.0f}")
        typer.echo(f"  Revolver drawn       ${float(cash[1]):>14,.0f}")
    errors = [f for f in result.tick.findings if f.severity == "error"]
    warns = [f for f in result.tick.findings if f.severity == "warn"]
    typer.echo(f"  Sanity suite          {len(errors)} error(s), {len(warns)} warning(s)")


@app.command()
def tick(
    days: int = typer.Option(1, help="Number of sim-days to advance."),
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    quiet: bool = typer.Option(False, "--quiet", help="Suppress per-day progress."),
    agents: bool | None = typer.Option(
        None,
        "--agents/--no-agents",
        help="Run the LLM department agents. Defaults to config [agents].enabled.",
    ),
    db: Path = DB_OPTION,
    checkpoint: bool | None = typer.Option(
        None,
        "--checkpoint/--no-checkpoint",
        help="Snapshot the database before each agent day. Defaults to config "
             "[checkpoints].enabled.",
    ),
    leadership: bool = LEADERSHIP_OPTION,
    verbose: bool = VERBOSE_OPTION,
) -> None:
    """Advance the simulation by N days, running the deterministic daily engine."""
    from agentic_company.agents.base import LineStopped
    from agentic_company.checkpoints import build_before_day_hook
    from agentic_company.simulation import SimulationEnded, run_tick

    settings = _with_verbose(with_db_path(load_settings(config), db), verbose)
    if checkpoint is not None:
        settings = settings.model_copy(
            update={"checkpoints": settings.checkpoints.model_copy(
                update={"enabled": checkpoint}
            )}
        )
    use_agents = settings.agents.enabled if agents is None else agents
    conn = init_db(Path(settings.db.path))
    try:
        state = read_state(conn)
        if state is None:
            typer.echo("sim.state is empty — run `sim init` first.")
            raise typer.Exit(code=1)
        # A genesis company's purchasing thresholds beat the config file's,
        # which were calibrated against the fixture world.
        settings = apply_company_profile(settings, state.company_profile)
        settings = settings.model_copy(
            update={
                "agents": settings.agents.model_copy(
                    update={"enabled": use_agents}
                )
            }
        )
        state = _audit_runtime_config(conn, state, settings)

        def progress(sim_date: date, index: int, total: int) -> None:
            # The day is committed before this fires, so the heartbeat reads
            # real rows: is the warehouse shipping, is procurement landing
            # orders, and is there stock left to sell.
            if not quiet:
                revenue = conn.execute(
                    "SELECT coalesce(sum(dtc_revenue + wholesale_revenue), 0) "
                    "FROM finance.pnl_daily WHERE sim_date = ?",
                    [sim_date],
                ).fetchone()[0]
                on_hand, available, on_order = conn.execute(
                    "SELECT coalesce(sum(on_hand_units), 0), "
                    "       coalesce(sum(available_units), 0), "
                    "       coalesce(sum(on_order_units), 0) "
                    "FROM ops.inventory_snapshots WHERE sim_date = ?",
                    [sim_date],
                ).fetchone()
                typer.echo(
                    f"  [{index:>4}/{total}] {sim_date}"
                    f"  rev ${float(revenue):>11,.0f}"
                    f"  on-hand {int(on_hand):>9,}"
                    f"  avail {int(available):>9,}"
                    f"  on-order {int(on_order):>9,}"
                )
            if leadership:
                _echo_leadership(conn, sim_date)

        weekly = monthly = quarterly = after_day = None
        if use_agents:
            from agentic_company.agents import build_all_hooks

            try:
                hooks = build_all_hooks(settings)
            except RuntimeError as exc:
                typer.echo(str(exc))
                raise typer.Exit(code=1) from None
            weekly, monthly, quarterly, after_day = (
                hooks.weekly,
                hooks.monthly,
                hooks.quarterly,
                hooks.after_day,
            )

        mode = "with agents" if use_agents else "rules-only"
        where = f" on branch {state.branch_name}" if state.branch_name else ""
        typer.echo(f"Ticking {days} day(s) from {state.sim_date}{where} ({mode})...")
        try:
            result = run_tick(
                conn,
                days,
                settings=settings,
                on_weekly_agents=weekly,
                on_monthly_sop=monthly,
                on_quarterly=quarterly,
                on_after_day=after_day,
                on_before_day=(
                    build_before_day_hook(settings, state.run_id)
                    if use_agents
                    else None
                ),
                progress=progress,
            )
        except SimulationEnded as exc:
            typer.echo(str(exc))
            raise typer.Exit(code=1) from None
        except LineStopped as exc:
            # The day rolled back, so sim.state still points at the last day
            # that completed and re-running this same command resumes from the
            # failed day. Say so, rather than leaving a traceback.
            typer.echo("")
            typer.echo(str(exc))
            resumed = exc.sim_date
            typer.echo("")
            typer.echo(f"  Last completed day : {resumed - timedelta(days=1)}")
            typer.echo(f"  Resumes from       : {resumed}")
            typer.echo("  Run with --no-agents to continue rules-only, or set")
            typer.echo('  [agents] on_error = "degrade" to carry on past failures.')
            raise typer.Exit(code=1) from None

        typer.echo("")
        typer.echo(f"Simulated {result.start_date} .. {result.end_date}")
        _echo_tick_summary(conn, result)
        if not result.ok:
            raise typer.Exit(code=1)
    finally:
        conn.close()


def _echo_leadership(conn, sim_date: date) -> None:
    """Print the day's committed CEO and Board prose without abbreviation.

    This runs only from the post-commit progress callback. Reading the public
    decision/minute records here keeps rejected drafts, repair attempts, and a
    later rolled-back day out of what is meant to be a business narrative.
    """
    ceo = conn.execute(
        "SELECT memo_summary, rationale "
        "FROM ground_truth.decisions "
        "WHERE sim_date = ? AND agent_role = 'ceo' "
        "AND decision_type = 'ceo_decision' AND llm_call_id IS NOT NULL "
        "ORDER BY decision_id DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if ceo:
        memo_summary, rationale = ceo
        typer.echo("")
        typer.echo(f"── CEO · {sim_date} ──")
        if memo_summary:
            typer.echo(str(memo_summary))
        if rationale:
            if memo_summary:
                typer.echo("")
            typer.echo("Why:")
            typer.echo(str(rationale))

    board = conn.execute(
        "SELECT body, board_feedback, ceo_llm_call_id "
        "FROM comms.board_minutes minutes WHERE minutes.sim_date = ? "
        "ORDER BY minutes_id DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if not board:
        return
    body, feedback, ceo_llm_call_id = board
    if ceo_llm_call_id and body:
        typer.echo("")
        typer.echo(f"── CEO → Board · {sim_date} ──")
        typer.echo(str(body))
    if feedback:
        typer.echo("")
        typer.echo(f"── Board → CEO · {sim_date} ──")
        typer.echo(str(feedback))


def _echo_tick_summary(conn, result) -> None:
    row = conn.execute(
        "SELECT coalesce(sum(dtc_revenue), 0), coalesce(sum(wholesale_revenue), 0), "
        "       coalesce(sum(net_income), 0) FROM finance.pnl_daily "
        "WHERE sim_date >= ? AND sim_date <= ?",
        [result.start_date, result.end_date],
    ).fetchone()
    cash = conn.execute(
        "SELECT closing_cash, credit_line_drawn FROM finance.cash_daily WHERE sim_date = ?",
        [result.end_date],
    ).fetchone()
    typer.echo(f"  DTC revenue        ${float(row[0]):>14,.0f}")
    typer.echo(f"  Wholesale revenue  ${float(row[1]):>14,.0f}")
    typer.echo(f"  Net income         ${float(row[2]):>14,.0f}")
    if cash:
        typer.echo(f"  Closing cash       ${float(cash[0]):>14,.0f}")
        typer.echo(f"  Revolver drawn     ${float(cash[1]):>14,.0f}")
    errors = [f for f in result.findings if f.severity == "error"]
    warns = [f for f in result.findings if f.severity == "warn"]
    typer.echo(f"  Sanity suite       {len(errors)} error(s), {len(warns)} warning(s)")


@app.command("dev-seed")
def dev_seed(
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    start_date: str = typer.Option("2026-03-02", help="First day the engine will simulate."),
) -> None:
    """Load the test fixture company for manual engine runs.

    Development scaffolding only — the real company comes from `sim genesis`.
    Requires the test package to be importable.
    """
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
    from fixtures import (  # type: ignore[import-not-found]
        fixture_summary,
        seed_fixture_world,
    )

    settings = load_settings(config)
    conn = init_db(Path(settings.db.path))
    try:
        opening = seed_fixture_world(conn, date.fromisoformat(start_date), settings.seed)
        summary = fixture_summary(conn)
    finally:
        conn.close()

    typer.echo(f"Seeded the fixture world into {settings.db.path}.")
    for key, value in summary.items():
        typer.echo(f"  {key:<24} {value}")
    typer.echo(f"  day zero                 {opening} (first simulated day is {start_date})")
    typer.echo("")
    typer.echo("Next: uv run sim tick --days 30")


@app.command()
def checkpoints(
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    db: Path = DB_OPTION,
    run_id: str = typer.Option(
        None, help="Run to list. Defaults to the run in the target database."
    ),
) -> None:
    """List the checkpoints a run can be branched from."""
    from agentic_company.checkpoints import list_checkpoints

    settings = with_db_path(load_settings(config), db)
    db_path = Path(settings.db.path)
    if not db_path.exists():
        typer.echo(f"{db_path} does not exist — run `sim init` first.")
        raise typer.Exit(code=1)

    conn = init_db(db_path)
    try:
        state = read_state(conn)
    finally:
        conn.close()
    resolved_run = run_id or (state.run_id if state else None)
    if resolved_run is None:
        typer.echo("No run id — this database was created before checkpointing existed.")
        raise typer.Exit(code=1)

    found = list_checkpoints(settings, resolved_run)
    label = f"branch {state.branch_name}" if state and state.branch_name else "main timeline"
    typer.echo(f"run {resolved_run}  ({label})")
    if not found:
        typer.echo("")
        typer.echo("No checkpoints yet. They are written before agent days, so tick")
        typer.echo("at least as far as the next Monday.")
        return

    typer.echo("")
    typer.echo(f"  {'sim_date':<12} {'size':>9}  decision point")
    for info in found:
        typer.echo(
            f"  {str(info.sim_date):<12} {info.size_mb:>8.1f}M  {info.reason}"
        )
    typer.echo("")
    typer.echo(f"{len(found)} checkpoint(s), {sum(c.size_mb for c in found):,.0f}MB total")
    typer.echo(f"Branch from one with:  uv run sim branch --from {found[-1].sim_date} --name try-again")


@app.command("prune-checkpoints")
def prune_checkpoints(
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Delete eligible checkpoints. Without this flag the command is read-only.",
    ),
) -> None:
    """Retain only the two newest checkpoints in every existing run."""
    from agentic_company.checkpoints import (
        apply_checkpoint_maintenance,
        plan_checkpoint_maintenance,
    )

    settings = load_settings(config)
    report = plan_checkpoint_maintenance(settings)

    if not apply:
        typer.echo("DRY RUN — no files were deleted. Pass --apply to delete eligible files.")

    for info in report.removable:
        typer.echo(f"Would remove: {info.path} ({info.size_bytes:,} bytes)")

    for artifact in report.preserved:
        typer.echo(f"Preserved: {artifact.path} ({artifact.reason})")

    typer.echo(
        f"Would remove {len(report.removable)} checkpoint file(s), "
        f"{report.total_bytes:,} bytes total."
    )
    if not apply:
        return

    deleted = apply_checkpoint_maintenance(settings, report)
    typer.echo(
        f"Removed {len(deleted)} checkpoint file(s), "
        f"{sum(info.size_bytes for info in deleted):,} bytes total."
    )


@app.command()
def branch(
    from_date: str = typer.Option(
        ..., "--from", help="Checkpoint date to branch from, ISO format."
    ),
    name: str = typer.Option(..., "--name", help="Branch name, e.g. 'held-the-line'."),
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    db: Path = DB_OPTION,
    run_id: str = typer.Option(
        None, help="Run to branch from. Defaults to the run in the target database."
    ),
    branch_seed: int = typer.Option(
        None,
        help="Override the physics seed on the branch. Without this the branch "
             "replays identical physics and only the agents diverge.",
    ),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Replace an existing branch database of the same name."
    ),
) -> None:
    """Fork a new timeline from a checkpoint and re-run it from that day.

    The branch is an independent database file. The original run is not touched
    and continues to be the default target of every other command.
    """
    from agentic_company.checkpoints import CheckpointError, create_branch

    settings = with_db_path(load_settings(config), db)
    db_path = Path(settings.db.path)
    if not db_path.exists():
        typer.echo(f"{db_path} does not exist — run `sim init` first.")
        raise typer.Exit(code=1)

    conn = init_db(db_path)
    try:
        state = read_state(conn)
    finally:
        conn.close()
    resolved_run = run_id or (state.run_id if state else None)
    if resolved_run is None:
        typer.echo("No run id — this database was created before checkpointing existed.")
        raise typer.Exit(code=1)

    try:
        created = create_branch(
            settings,
            source_run_id=resolved_run,
            from_date=date.fromisoformat(from_date),
            name=name,
            branch_seed=branch_seed,
            overwrite=overwrite,
        )
    except CheckpointError as exc:
        typer.echo(f"Cannot branch: {exc}")
        raise typer.Exit(code=1) from None

    typer.echo(f"Branched {created.name} from {created.parent_run_id} at {created.diverged_at}.")
    typer.echo("")
    typer.echo(f"  database          {created.path}")
    typer.echo(f"  run id            {created.run_id}")
    typer.echo(f"  physics seed      {created.seed}"
               + ("  (overridden)" if branch_seed is not None else "  (same as parent)"))
    typer.echo(f"  publishes to      md:{created.publish_database}")
    typer.echo("")
    typer.echo("The next tick re-runs that day with fresh agent decisions:")
    typer.echo(f"  uv run sim tick --db {created.path} --days 7")


@app.command()
def status(
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    db: Path = DB_OPTION,
) -> None:
    """Report run health, pacing, and the MotherDuck publish watermark."""
    from agentic_company.publish import last_publish

    settings = with_db_path(load_settings(config), db)
    db_path = Path(settings.db.path)
    if not db_path.exists():
        typer.echo(f"{db_path} does not exist — run `sim init` first.")
        raise typer.Exit(code=1)

    conn = init_db(db_path)
    try:
        state = read_state(conn)
        if state is None:
            typer.echo("sim.state is empty — run `sim init` first.")
            raise typer.Exit(code=1)

        day_count = conn.execute("SELECT count(*) FROM finance.pnl_daily").fetchone()[0]
        mtd = conn.execute(
            "SELECT coalesce(sum(dtc_revenue), 0), coalesce(sum(wholesale_revenue), 0) "
            "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date <= ?",
            [month_start(state.sim_date), state.sim_date],
        ).fetchone()
        cash_row = conn.execute(
            "SELECT closing_cash, credit_line_drawn, credit_line_limit FROM finance.cash_daily "
            "WHERE sim_date <= ? ORDER BY sim_date DESC LIMIT 1",
            [state.sim_date],
        ).fetchone()
        active_skus = conn.execute(
            "SELECT count(*) FROM catalog.skus WHERE coalesce(is_active, true)"
        ).fetchone()[0]
        publish_info = last_publish(conn)
    finally:
        conn.close()

    typer.echo(f"sim_date       {state.sim_date}   phase={state.phase}   seed={state.seed}")
    typer.echo(f"days simulated {day_count}")
    typer.echo(f"active SKUs    {active_skus}")
    typer.echo(f"run            {state.run_id or 'unknown'}   {db_path}")
    if state.branch_name:
        typer.echo(
            f"branch         {state.branch_name} — forked from {state.parent_run_id} "
            f"at {state.diverged_at}"
        )
    endgame = state.company_profile.get("endgame") or {}
    if endgame:
        verb = "ended" if endgame.get("status") == "ended" else "winding down since"
        typer.echo(
            f"ending         {endgame.get('ending', 'unknown')} — {verb} "
            f"{endgame.get('ended_on') or endgame.get('began_on')}"
        )
        if endgame.get("reason"):
            typer.echo(f"               {endgame['reason']}")
    typer.echo("")
    typer.echo("Revenue MTD")
    typer.echo(f"  DTC          ${float(mtd[0]):>14,.0f}")
    typer.echo(f"  Wholesale    ${float(mtd[1]):>14,.0f}")
    if cash_row:
        typer.echo("")
        typer.echo("Cash")
        typer.echo(f"  Closing cash ${float(cash_row[0]):>14,.0f}")
        typer.echo(f"  Revolver     ${float(cash_row[1]):>14,.0f} drawn of ${float(cash_row[2]):>,.0f}")
    typer.echo("")
    if publish_info is None:
        typer.echo("MotherDuck     never published")
    else:
        typer.echo(f"MotherDuck     last published {publish_info['finished_at']}")
        typer.echo(f"               target        {publish_info['target']}")
        typer.echo(f"               watermark     {publish_info['watermark_sim_date']}")
        typer.echo(
            f"               {publish_info['tables_published']} table(s), "
            f"{publish_info['rows_published']} row(s) published that run"
        )


@app.command("audit")
def audit_erp(
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    db: Path = DB_OPTION,
) -> None:
    """Run the exhaustive ERP document-graph consistency audit."""
    from agentic_company.erp import procure_to_pay
    from agentic_company.erp.order_to_cash_integrity import (
        StructuralViolation as O2CStructuralViolation,
    )
    from agentic_company.integrity import assert_world_consistent

    settings = with_db_path(load_settings(config), db)
    db_path = Path(settings.db.path)
    if not db_path.exists():
        typer.echo(f"{db_path} does not exist — run `sim init` first.")
        raise typer.Exit(code=1)

    conn = init_db(db_path)
    try:
        if read_state(conn) is None:
            typer.echo("sim.state is empty — run `sim init` first.")
            raise typer.Exit(code=1)
        try:
            assert_world_consistent(conn)
        except (
            procure_to_pay.StructuralViolation,
            O2CStructuralViolation,
            RuntimeError,
        ) as exc:
            typer.echo(f"ERP audit failed: {exc}")
            raise typer.Exit(code=1) from None
    finally:
        conn.close()

    typer.echo(
        "ERP audit passed — P2P, O2C, financing, and cash history are consistent."
    )


@app.command("action-surface-gate")
def action_surface_gate(
    start_date: str = typer.Option(
        ..., help="First live-agent simulation date, ISO format."
    ),
    end_date: str = typer.Option(
        ..., help="Last live-agent simulation date, ISO format."
    ),
    artifact_dir: Path = typer.Option(
        ..., "--artifacts", help="Directory for the JSON ledger and Markdown report."
    ),
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    db: Path = DB_OPTION,
) -> None:
    """Prove material exception/action/outcome/briefing chains for a live run."""
    import duckdb

    from agentic_company.action_surface import run_gate, write_artifacts

    settings = with_db_path(load_settings(config), db)
    db_path = Path(settings.db.path)
    if not db_path.exists():
        typer.echo(f"{db_path} does not exist.")
        raise typer.Exit(code=1)
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    if end < start:
        typer.echo("end-date must not precede start-date.")
        raise typer.Exit(code=1)

    # The gate is diagnostic and must be safe even when pointed at the primary
    # company database: no migrations, temp tables, or report rows are written.
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        result = run_gate(conn, start, end)
    finally:
        conn.close()
    ledger, report = write_artifacts(result, artifact_dir)

    typer.echo(f"Action-surface gate: {'PASS' if result.ok else 'FAIL'}")
    typer.echo(f"  ledger  {ledger}")
    typer.echo(f"  report  {report}")
    typer.echo(
        f"  exceptions {len(result.chains)}  attempts {len(result.attempts)}  "
        f"failures {len(result.failures)}"
    )
    for failure in result.failures[:20]:
        typer.echo(f"  - {failure}")
    if not result.ok:
        raise typer.Exit(code=1)


@app.command("repair-accounting-checkpoint")
def repair_accounting_checkpoint(
    source: Path = typer.Option(
        ..., "--source", help="Checkpoint database to copy; it is never modified."
    ),
    output: Path = typer.Option(
        ..., "--output", help="New isolated database that receives the repair."
    ),
) -> None:
    """Canonicalize legacy accounting in a copied pre-liquidation checkpoint."""
    from agentic_company.accounting_repair import (
        AccountingRepairError,
        repair_checkpoint,
    )

    try:
        report, report_path = repair_checkpoint(source, output)
    except AccountingRepairError as exc:
        typer.echo(f"Accounting repair refused: {exc}")
        raise typer.Exit(code=1) from exc

    typer.echo(f"Accounting checkpoint repaired: {report.output}")
    typer.echo(
        "  legacy revolver entries "
        f"{report.legacy_revolver_entries_reclassified}; "
        f"facilities synchronized {len(report.revolvers_synchronized)}; "
        f"contra closes {len(report.contra_opex_closes)}"
    )
    typer.echo(f"  report {report_path}")


@app.command()
def publish(
    target: str = typer.Option(
        None, help="ATTACH string, e.g. md:agentic_company or a local file path. "
        "Defaults to md:<motherduck.database> from config."
    ),
    since: str = typer.Option(
        None, help="ISO date. Forces a resync of every sim_date row after this date."
    ),
    full: bool = typer.Option(
        False, "--full", help="Force a full refresh of every table, not just an incremental sync."
    ),
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    db: Path = DB_OPTION,
) -> None:
    """Incrementally sync the published schemas to MotherDuck.

    A branch publishes to its own database (`<database>__<branch>`) so two
    timelines of the same company cannot overwrite each other's rows — an
    auditor reading the result would be looking at a history that never happened.
    """
    from agentic_company.checkpoints import publish_database
    from agentic_company.publish import publish as publish_to_target

    settings = with_db_path(load_settings(config), db)

    db_path = Path(settings.db.path)
    if not db_path.exists():
        typer.echo(f"{db_path} does not exist — run `sim init` first.")
        raise typer.Exit(code=1)

    conn = init_db(db_path)
    try:
        state = read_state(conn)
        if state is None:
            typer.echo("sim.state is empty — run `sim init` first.")
            raise typer.Exit(code=1)

        resolved_target = target or f"md:{publish_database(settings, state.branch_name)}"
        if resolved_target.startswith("md:") and not os.environ.get("motherduck_token"):
            typer.echo("motherduck_token is not set — publishing to MotherDuck needs it.")
            typer.echo("  export motherduck_token=...")
            raise typer.Exit(code=1)

        since_date = date.fromisoformat(since) if since else None
        typer.echo(f"Publishing to {resolved_target}...")
        report = publish_to_target(conn, resolved_target, since=since_date, full=full)
    finally:
        conn.close()

    typer.echo(f"Done in {report.duration_seconds:.1f}s — {len(report.tables)} table(s).")
    for t in sorted(report.tables, key=lambda t: (t.schema, t.table)):
        if t.rows_published:
            name = f"{t.schema}.{t.table}"
            typer.echo(f"  {name:<32} {t.rows_published:>8} row(s)  [{t.mode}]")
    typer.echo(f"Total rows published: {report.total_rows_published}")
    typer.echo(f"Watermark: {report.watermark}")


@app.command()
def reset(
    config: Path = typer.Option(Path("config.toml"), help="Path to config.toml."),
    yes: bool = typer.Option(False, "--yes", help="Confirm deletion of the database."),
) -> None:
    """Delete the local DuckDB file."""
    settings = load_settings(config)
    db_path = Path(settings.db.path)
    if not yes:
        typer.echo(f"Refusing to delete {db_path} without --yes.")
        raise typer.Exit(code=1)
    if db_path.exists():
        db_path.unlink()
        typer.echo(f"Deleted {db_path}.")
    else:
        typer.echo(f"Nothing to delete — {db_path} does not exist.")


if __name__ == "__main__":
    app()
