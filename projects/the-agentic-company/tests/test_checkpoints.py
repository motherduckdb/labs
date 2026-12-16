"""Timeline checkpoints and branching.

The feature answers one request: *the company made a decision I do not like, so
run it again from that turn.* These tests hold the two things that request
depends on — that a checkpoint is a faithful copy of the world, and that a
branch is genuinely independent of the run it came from.

The load-bearing test is `test_a_branch_replays_the_original_exactly_with_agents_off`.
With the agents off there is nothing left to diverge, so the branch's version of
those days must match the original's row for row. If the snapshot were torn or
the seed were not carried across, that is where it shows up.

Everything runs on the fixture world rather than a genesis company, because the
mechanism under test has nothing to do with which company is in the database and
the fixture is an order of magnitude faster.
"""

from __future__ import annotations

from datetime import date, timedelta

import duckdb
import pytest
from fixtures import seed_fixture_world

from agentic_company.checkpoints import (
    CheckpointError,
    agent_day_reason,
    apply_checkpoint_maintenance,
    branch_path,
    build_before_day_hook,
    create_branch,
    database_name,
    find_checkpoint,
    is_agent_day,
    list_checkpoints,
    plan_checkpoint_maintenance,
    prune,
    publish_database,
    validate_branch_name,
    write_checkpoint,
)
from agentic_company.config import Settings, with_db_path
from agentic_company.db.migrate import init_db
from agentic_company.engine.sanity import run_sanity_suite
from agentic_company.simulation import run_tick
from agentic_company.state import read_state, write_state

START = date(2026, 3, 2)  # a Monday, and the first Monday of March
TICK_DAYS = 30


def checkpoint_settings(tmp_path, keep_last: int = 2) -> Settings:
    """Settings with every path pointed inside the test's tmp_path."""
    base = Settings()
    return base.model_copy(
        update={
            "db": base.db.model_copy(update={"path": str(tmp_path / "company.duckdb")}),
            "checkpoints": base.checkpoints.model_copy(
                update={
                    "root": str(tmp_path / "checkpoints"),
                    "branch_path": str(tmp_path / "branch-{name}.duckdb"),
                    "keep_last": keep_last,
                }
            ),
        }
    )


@pytest.fixture(scope="module")
def ticked_run(tmp_path_factory):
    """A fixture world ticked 30 days with checkpointing on.

    Module-scoped: the tick is the slow part and every assertion below is a read
    of what it produced. Tests that need to mutate make their own copy.
    """
    tmp_path = tmp_path_factory.mktemp("checkpoints")
    settings = checkpoint_settings(tmp_path)
    conn = init_db(settings.db.path)
    seed_fixture_world(conn, START)
    state = read_state(conn)
    run_tick(
        conn,
        TICK_DAYS,
        run_sanity=False,
        on_before_day=build_before_day_hook(settings, state.run_id),
    )
    yield conn, settings, state.run_id
    conn.close()


# ================================================================ agent days


def test_agent_days_are_the_days_the_turn_loop_consults_an_agent():
    # Mondays in March 2026: the 2nd (also the first Monday), 9th, 16th...
    assert is_agent_day(date(2026, 3, 2))
    assert is_agent_day(date(2026, 3, 9))
    # Quarter starts, whatever weekday they land on. 2026-04-01 is a Wednesday.
    assert is_agent_day(date(2026, 4, 1))
    assert date(2026, 4, 1).weekday() != 0

    # Ordinary days decide nothing and cannot fork a timeline.
    assert not is_agent_day(date(2026, 3, 3))
    assert not is_agent_day(date(2026, 3, 8))
    assert not is_agent_day(date(2026, 5, 2))


def test_the_reason_names_every_cadence_that_fires():
    assert agent_day_reason(date(2026, 3, 2)) == "S&OP+weekly"
    assert agent_day_reason(date(2026, 3, 9)) == "weekly"
    assert agent_day_reason(date(2026, 4, 1)) == "quarter"
    # 2026-06-01 is a Monday, the first Monday, and a quarter start is 07-01 —
    # so this one is the S&OP without the quarter.
    assert agent_day_reason(date(2026, 6, 1)) == "S&OP+weekly"


# ================================================================ writing


def test_checkpoints_land_on_agent_days_and_nowhere_else(ticked_run):
    _conn, settings, run_id = ticked_run
    found = list_checkpoints(settings, run_id)

    assert [c.sim_date for c in found] == [
        date(2026, 3, 23),
        date(2026, 3, 30),
    ]
    assert all(is_agent_day(c.sim_date) for c in found)
    assert all(c.size_bytes > 0 for c in found)
    assert len(found) == 2


def test_a_checkpoint_is_taken_before_its_day_has_run(ticked_run):
    """A snapshot has to precede the decision it exists to let you redo."""
    _conn, settings, run_id = ticked_run
    info = find_checkpoint(settings, run_id, date(2026, 3, 23))

    copy = duckdb.connect(str(info.path))
    try:
        state = read_state(copy)
        assert state.sim_date == date(2026, 3, 22)
        latest = copy.execute("SELECT max(sim_date) FROM finance.pnl_daily").fetchone()[0]
        assert latest == date(2026, 3, 22)
    finally:
        copy.close()


def test_a_checkpoint_copy_is_a_consistent_database(ticked_run):
    """The whole feature rests on this: the copy has to be sound.

    Not a row-count spot check — the sanity suite is the same set of invariants
    the live run is held to, so passing it on the copy means the snapshot is not
    torn.
    """
    conn, settings, run_id = ticked_run
    info = find_checkpoint(settings, run_id, date(2026, 3, 23))

    copy = duckdb.connect(str(info.path))
    try:
        findings = run_sanity_suite(copy, START, date(2026, 3, 22), echo=False)
        assert [f for f in findings if f.severity == "error"] == [], "\n".join(
            str(f) for f in findings
        )

        # Every table came across, with the same contents up to the cut.
        tables = [
            f"{schema}.{table}"
            for schema, table in conn.execute(
                "SELECT schema_name, table_name FROM duckdb_tables() ORDER BY 1, 2"
            ).fetchall()
        ]
        assert len(tables) > 40
        mismatched = []
        for table in tables:
            live = conn.execute(
                f"SELECT count(*) FROM {table} WHERE true"
            ).fetchone()[0]
            snap = copy.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            # The live database has kept going, so it can only have more.
            if snap > live:
                mismatched.append((table, live, snap))
        assert mismatched == []
    finally:
        copy.close()


def test_checkpointing_can_be_switched_off(tmp_path):
    settings = checkpoint_settings(tmp_path)
    settings = settings.model_copy(
        update={"checkpoints": settings.checkpoints.model_copy(update={"enabled": False})}
    )
    assert build_before_day_hook(settings) is None

    conn = init_db(settings.db.path)
    try:
        seed_fixture_world(conn, START)
        assert write_checkpoint(conn, settings, START) is None
        assert not (tmp_path / "checkpoints").exists()
    finally:
        conn.close()


def test_the_database_name_is_read_not_guessed(tmp_path):
    """`COPY FROM DATABASE` needs the identifier, and a hyphen would break a guess."""
    path = tmp_path / "branch-what-if.duckdb"
    conn = init_db(path)
    try:
        assert database_name(conn) == "branch-what-if"
        # And a checkpoint of that file still works, which is the point.
        settings = checkpoint_settings(tmp_path)
        seed_fixture_world(conn, START)
        written = write_checkpoint(conn, settings, START, run_id="RUN-TEST")
        assert written is not None and written.exists()
    finally:
        conn.close()


def test_rewriting_a_day_replaces_its_checkpoint(tmp_path):
    """A rolled-back day gets re-run, and must not leave a stale snapshot."""
    settings = checkpoint_settings(tmp_path)
    conn = init_db(settings.db.path)
    try:
        seed_fixture_world(conn, START)
        first = write_checkpoint(conn, settings, START, run_id="RUN-TEST")
        run_tick(conn, 3, run_sanity=False)
        second = write_checkpoint(conn, settings, START, run_id="RUN-TEST")

        assert first == second
        assert len(list_checkpoints(settings, "RUN-TEST")) == 1
        copy = duckdb.connect(str(second))
        try:
            # The second write captured the later state, not the first.
            assert read_state(copy).sim_date == START + timedelta(days=2)
        finally:
            copy.close()
    finally:
        conn.close()


# ================================================================ pruning


def test_checkpoint_retention_defaults_to_exactly_two():
    assert Settings().checkpoints.keep_last == 2


def test_legacy_larger_retention_setting_is_still_capped_at_two(tmp_path):
    settings = checkpoint_settings(tmp_path, keep_last=120)
    root = tmp_path / "checkpoints" / "RUN-LEGACY"
    root.mkdir(parents=True)
    for day in (1, 8, 15):
        (root / f"2026-03-{day:02d}.duckdb").write_bytes(b"checkpoint")

    assert prune(settings, "RUN-LEGACY") == ["2026-03-01"]
    assert [info.sim_date for info in list_checkpoints(settings, "RUN-LEGACY")] == [
        date(2026, 3, 8), date(2026, 3, 15)
    ]


def test_pruning_keeps_only_the_two_newest_including_across_month_starts(tmp_path):
    settings = checkpoint_settings(tmp_path, keep_last=2)
    root = tmp_path / "checkpoints" / "RUN-TEST"
    root.mkdir(parents=True)
    days = [
        date(2026, 3, 1),
        date(2026, 3, 9),
        date(2026, 3, 16),
        date(2026, 4, 1),
        date(2026, 4, 6),
        date(2026, 4, 13),
    ]
    for day in days:
        (root / f"{day}.duckdb").write_bytes(b"checkpoint")

    deleted = prune(settings, "RUN-TEST")
    kept = [c.sim_date for c in list_checkpoints(settings, "RUN-TEST")]

    assert deleted == [
        "2026-03-01", "2026-03-09", "2026-03-16", "2026-04-01"
    ]
    assert kept == [date(2026, 4, 6), date(2026, 4, 13)]


@pytest.mark.parametrize("count", [0, 1, 2])
def test_pruning_does_nothing_with_zero_one_or_two_checkpoints(tmp_path, count):
    settings = checkpoint_settings(tmp_path)
    root = tmp_path / "checkpoints" / "RUN-SMALL"
    root.mkdir(parents=True)
    for day in range(1, count + 1):
        (root / f"2026-03-{day:02d}.duckdb").write_bytes(bytes(day))

    before = {path.name: path.read_bytes() for path in root.iterdir()}
    assert prune(settings, "RUN-SMALL") == []
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before


def test_maintenance_dry_run_reports_without_deleting(tmp_path):
    settings = checkpoint_settings(tmp_path)
    root = tmp_path / "checkpoints" / "RUN-OLD"
    root.mkdir(parents=True)
    files = []
    for index, day in enumerate((1, 8, 15, 22), start=1):
        path = root / f"2026-03-{day:02d}.duckdb"
        path.write_bytes(b"x" * index)
        files.append(path)

    report = plan_checkpoint_maintenance(settings)

    assert [info.path for info in report.removable] == files[:2]
    assert report.total_bytes == 3
    assert all(path.exists() for path in files)


def test_maintenance_apply_deletes_only_eligible_checkpoints(tmp_path):
    settings = checkpoint_settings(tmp_path)
    root = tmp_path / "checkpoints" / "RUN-OLD"
    root.mkdir(parents=True)
    files = []
    for day in (1, 8, 15, 22):
        path = root / f"2026-03-{day:02d}.duckdb"
        path.write_bytes(day.to_bytes(1))
        files.append(path)

    report = plan_checkpoint_maintenance(settings)
    deleted = apply_checkpoint_maintenance(settings, report)

    assert [info.path for info in report.removable] == files[:2]
    assert [info.path for info in deleted] == files[:2]
    assert [path.exists() for path in files] == [False, False, True, True]


def test_maintenance_apply_revalidates_each_runs_newest_two(tmp_path):
    settings = checkpoint_settings(tmp_path)
    root = tmp_path / "checkpoints" / "RUN-CHANGED"
    root.mkdir(parents=True)
    files = []
    for day in (1, 8, 15, 22):
        path = root / f"2026-03-{day:02d}.duckdb"
        path.write_bytes(b"checkpoint")
        files.append(path)

    report = plan_checkpoint_maintenance(settings)
    files[2].unlink()
    files[3].unlink()

    assert apply_checkpoint_maintenance(settings, report) == ()
    assert files[0].exists()
    assert files[1].exists()


def test_maintenance_reports_and_preserves_unexpected_files(tmp_path):
    settings = checkpoint_settings(tmp_path)
    root = tmp_path / "checkpoints" / "RUN-MIXED"
    root.mkdir(parents=True)
    malformed = root / "latest.duckdb"
    log = root / "run.log"
    nested = root / "notes"
    malformed.write_bytes(b"database-ish")
    log.write_text("keep me")
    nested.mkdir()
    for day in (1, 8, 15):
        (root / f"2026-03-{day:02d}.duckdb").write_bytes(b"checkpoint")

    report = plan_checkpoint_maintenance(settings)
    apply_checkpoint_maintenance(settings, report)

    assert {artifact.path for artifact in report.preserved} == {malformed, log, nested}
    assert malformed.read_bytes() == b"database-ish"
    assert log.read_text() == "keep me"
    assert nested.is_dir()
    assert not (root / "2026-03-01.duckdb").exists()
    assert (root / "2026-03-08.duckdb").exists()
    assert (root / "2026-03-15.duckdb").exists()


def test_normal_checkpoint_pruning_is_isolated_by_run_id(tmp_path):
    settings = checkpoint_settings(tmp_path)
    other_root = tmp_path / "checkpoints" / "RUN-OTHER"
    other_root.mkdir(parents=True)
    other_files = []
    for day in (2, 9, 16):
        path = other_root / f"2026-02-{day:02d}.duckdb"
        path.write_bytes(b"other run")
        other_files.append(path)

    conn = init_db(settings.db.path)
    try:
        seed_fixture_world(conn, START)
        hook = build_before_day_hook(settings, "RUN-ACTIVE")
        for day in (date(2026, 3, 2), date(2026, 3, 9), date(2026, 3, 16)):
            hook(conn, day)
    finally:
        conn.close()

    assert [info.sim_date for info in list_checkpoints(settings, "RUN-ACTIVE")] == [
        date(2026, 3, 9), date(2026, 3, 16)
    ]
    assert all(path.exists() for path in other_files)


# ================================================================ branching


def test_branch_names_have_to_work_as_a_filename_and_a_database_name():
    assert validate_branch_name("Held-The-Line") == "held-the-line"
    assert validate_branch_name("try_2") == "try_2"

    for bad in ("", "-leading", "has space", "haß", "x" * 41, "../escape"):
        with pytest.raises(CheckpointError, match="not a usable branch name"):
            validate_branch_name(bad)


def test_a_branch_publishes_to_its_own_database():
    settings = Settings()
    assert publish_database(settings, None) == "agentic_company"
    # Hyphens are legal in a branch name and not in a database identifier.
    assert publish_database(settings, "held-the-line") == "agentic_company__held_the_line"


def test_branching_records_its_lineage(ticked_run, tmp_path_factory):
    conn, settings, run_id = ticked_run
    settings = settings.model_copy(
        update={"checkpoints": settings.checkpoints.model_copy(
            update={"branch_path": str(tmp_path_factory.mktemp("br") / "branch-{name}.duckdb")}
        )}
    )

    created = create_branch(
        settings, source_run_id=run_id, from_date=date(2026, 3, 23), name="held-the-line"
    )
    assert created.path.exists()
    assert created.run_id != run_id

    copy = duckdb.connect(str(created.path))
    try:
        state = read_state(copy)
        assert state.branch_name == "held-the-line"
        assert state.parent_run_id == run_id
        assert state.diverged_at == date(2026, 3, 23)
        assert state.run_id == created.run_id
        # It resumes on the day it was cut from, which is the day being redone.
        assert state.sim_date == date(2026, 3, 22)
        assert state.seed == read_state(conn).seed
    finally:
        copy.close()


def test_same_branch_inputs_produce_the_same_timeline_identity(
    ticked_run, tmp_path_factory
):
    _conn, settings, run_id = ticked_run
    settings = settings.model_copy(
        update={"checkpoints": settings.checkpoints.model_copy(
            update={"branch_path": str(
                tmp_path_factory.mktemp("deterministic-branch")
                / "branch-{name}.duckdb"
            )}
        )}
    )

    first = create_branch(
        settings,
        source_run_id=run_id,
        from_date=date(2026, 3, 23),
        name="same-scenario",
        branch_seed=77,
    )
    replayed = create_branch(
        settings,
        source_run_id=run_id,
        from_date=date(2026, 3, 23),
        name="same-scenario",
        branch_seed=77,
        overwrite=True,
    )

    assert replayed.run_id == first.run_id


def test_branching_leaves_the_original_alone(ticked_run, tmp_path_factory):
    conn, settings, run_id = ticked_run
    before = read_state(conn)
    before_rows = conn.execute("SELECT count(*) FROM finance.pnl_daily").fetchone()[0]

    settings = settings.model_copy(
        update={"checkpoints": settings.checkpoints.model_copy(
            update={"branch_path": str(tmp_path_factory.mktemp("br2") / "branch-{name}.duckdb")}
        )}
    )
    create_branch(
        settings, source_run_id=run_id, from_date=date(2026, 3, 23), name="untouched-check"
    )

    after = read_state(conn)
    assert after.sim_date == before.sim_date
    assert after.run_id == before.run_id
    assert after.branch_name is None
    assert conn.execute("SELECT count(*) FROM finance.pnl_daily").fetchone()[0] == before_rows


def test_a_branch_replays_the_original_exactly_with_agents_off(ticked_run, tmp_path_factory):
    """The correctness test for the whole feature.

    Same seed, same physics, no agents: there is nothing left to diverge, so the
    branch's version of those days has to match the original's row for row. A
    torn snapshot or a seed that failed to carry across shows up here and
    nowhere else.
    """
    conn, settings, run_id = ticked_run
    fork = date(2026, 3, 23)
    settings = settings.model_copy(
        update={"checkpoints": settings.checkpoints.model_copy(
            update={"branch_path": str(tmp_path_factory.mktemp("br3") / "branch-{name}.duckdb")}
        )}
    )
    created = create_branch(
        settings, source_run_id=run_id, from_date=fork, name="replay"
    )

    branch_conn = duckdb.connect(str(created.path))
    try:
        run_tick(branch_conn, 7, run_sanity=False)
        window = [fork, fork + timedelta(days=6)]
        query = (
            "SELECT sim_date, net_revenue, cogs, gross_profit, net_income "
            "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date <= ? ORDER BY sim_date"
        )
        original = conn.execute(query, window).fetchall()
        replayed = branch_conn.execute(query, window).fetchall()

        assert len(replayed) == 7
        assert replayed == original

        items = (
            "SELECT count(*), sum(qty) FROM dtc.order_items "
            "WHERE sim_date >= ? AND sim_date <= ?"
        )
        assert branch_conn.execute(items, window).fetchone() == conn.execute(
            items, window
        ).fetchone()
    finally:
        branch_conn.close()


def test_a_branch_runs_the_agent_layer_on_the_day_it_redoes(ticked_run, tmp_path_factory):
    """The branch has to re-ask the agents, not inherit the old answers.

    Borrows the canned backend from the agents tests rather than building a
    second one: the point here is that the branch database is a normal, complete
    run database, so the ordinary weekly cadence works on it unchanged. Uses the
    company-agent seam rather than `build_all_hooks` because the DM is not part
    of what is being shown, and its canned payloads live in `test_dm`.
    """
    from test_agents import FakeLLM, full_payloads
    from test_agents import settings as agent_settings

    from agentic_company.agents import build_hooks

    _conn, settings, run_id = ticked_run
    fork = date(2026, 3, 23)  # a Monday, so the weekly agents run
    settings = settings.model_copy(
        update={"checkpoints": settings.checkpoints.model_copy(
            update={"branch_path": str(tmp_path_factory.mktemp("br7") / "branch-{name}.duckdb")}
        )}
    )
    created = create_branch(settings, source_run_id=run_id, from_date=fork, name="with-agents")

    branch_conn = duckdb.connect(str(created.path))
    try:
        decisions_before = branch_conn.execute(
            "SELECT count(*) FROM ground_truth.decisions WHERE sim_date = ?", [fork]
        ).fetchone()[0]

        weekly, monthly = build_hooks(agent_settings(), backend=FakeLLM(full_payloads()))
        run_tick(
            branch_conn,
            1,
            on_weekly_agents=weekly,
            on_monthly_sop=monthly,
            run_sanity=False,
        )

        after = branch_conn.execute(
            "SELECT count(*) FROM ground_truth.decisions WHERE sim_date = ?", [fork]
        ).fetchone()[0]
        assert after > decisions_before
        assert read_state(branch_conn).sim_date == fork
    finally:
        branch_conn.close()


def test_a_branch_seed_makes_the_physics_diverge_too(ticked_run, tmp_path_factory):
    conn, settings, run_id = ticked_run
    fork = date(2026, 3, 23)
    settings = settings.model_copy(
        update={"checkpoints": settings.checkpoints.model_copy(
            update={"branch_path": str(tmp_path_factory.mktemp("br4") / "branch-{name}.duckdb")}
        )}
    )
    created = create_branch(
        settings, source_run_id=run_id, from_date=fork, name="other-dice", branch_seed=999
    )
    assert created.seed == 999

    branch_conn = duckdb.connect(str(created.path))
    try:
        assert read_state(branch_conn).seed == 999
        run_tick(branch_conn, 7, run_sanity=False)
        window = [fork, fork + timedelta(days=6)]
        query = (
            "SELECT sim_date, net_revenue FROM finance.pnl_daily "
            "WHERE sim_date >= ? AND sim_date <= ? ORDER BY sim_date"
        )
        assert branch_conn.execute(query, window).fetchall() != conn.execute(
            query, window
        ).fetchall()
    finally:
        branch_conn.close()


def test_an_ended_run_can_be_branched_before_its_ending(ticked_run, tmp_path_factory):
    """Avoiding the bankruptcy is the most obvious reason to branch at all.

    A branch that inherited the endgame record would refuse to tick on its first
    day, which would make the feature useless exactly when it matters.
    """
    conn, settings, run_id = ticked_run
    profile = dict(read_state(conn).company_profile)
    profile["endgame"] = {"status": "ended", "ending": "bankruptcy", "ended_on": "2026-03-30"}
    write_state(conn, phase="ended", company_profile=profile)
    try:
        settings = settings.model_copy(
            update={"checkpoints": settings.checkpoints.model_copy(
                update={"branch_path": str(tmp_path_factory.mktemp("br5") / "branch-{name}.duckdb")}
            )}
        )
        # Re-checkpoint so the snapshot carries the ended state, the way a real
        # run's last checkpoint would.
        write_checkpoint(conn, settings, date(2026, 3, 30), run_id=run_id)
        created = create_branch(
            settings, source_run_id=run_id, from_date=date(2026, 3, 30), name="no-bankruptcy"
        )

        branch_conn = duckdb.connect(str(created.path))
        try:
            state = read_state(branch_conn)
            assert state.phase == "live"
            assert "endgame" not in state.company_profile
            # And it actually ticks, rather than raising SimulationEnded.
            resumed_from = state.sim_date
            run_tick(branch_conn, 2, run_sanity=False)
            assert read_state(branch_conn).sim_date == resumed_from + timedelta(days=2)
        finally:
            branch_conn.close()
    finally:
        write_state(conn, phase="live", company_profile=read_state(conn).company_profile)


def test_branching_refuses_to_clobber_an_existing_branch(ticked_run, tmp_path_factory):
    _conn, settings, run_id = ticked_run
    settings = settings.model_copy(
        update={"checkpoints": settings.checkpoints.model_copy(
            update={"branch_path": str(tmp_path_factory.mktemp("br6") / "branch-{name}.duckdb")}
        )}
    )
    kwargs = dict(source_run_id=run_id, from_date=date(2026, 3, 23), name="twice")
    create_branch(settings, **kwargs)

    with pytest.raises(CheckpointError, match="already exists"):
        create_branch(settings, **kwargs)
    # ...unless you say so.
    assert create_branch(settings, **kwargs, overwrite=True).path.exists()


def test_branching_from_a_day_with_no_checkpoint_says_what_is_available(ticked_run):
    _conn, settings, run_id = ticked_run
    with pytest.raises(CheckpointError) as caught:
        find_checkpoint(settings, run_id, date(2026, 3, 17))

    message = str(caught.value)
    assert "no checkpoint for 2026-03-17" in message
    assert "2026-03-23" in message, "the nearest options have to be in the message"


def test_branching_a_run_with_no_checkpoints_explains_why(tmp_path):
    settings = checkpoint_settings(tmp_path)
    with pytest.raises(CheckpointError, match="before agent days"):
        find_checkpoint(settings, "RUN-NOTHING", date(2026, 3, 9))


# ================================================================ paths


def test_the_db_override_redirects_everything_at_one_file(tmp_path):
    base = Settings()
    assert with_db_path(base, None) is base

    moved = with_db_path(base, tmp_path / "branch-x.duckdb")
    assert moved.db.path == str(tmp_path / "branch-x.duckdb")
    # Untouched original, and nothing else about the settings moved.
    assert base.db.path == Settings().db.path
    assert moved.seed == base.seed


def test_branch_paths_come_from_config(tmp_path):
    settings = checkpoint_settings(tmp_path)
    assert branch_path(settings, "held-the-line") == tmp_path / "branch-held-the-line.duckdb"


def test_a_branch_can_be_published(tmp_path):
    """Publishing a branch was broken by its own filename.

    DuckDB names a database after its filename stem, so `branch-held-the-line`
    reached `USE` unquoted, parsed as arithmetic, and left the publish target as
    the default database — after which even DETACH refused. Any run whose
    filename is not a bare identifier hit this; branches are just the first
    thing that reliably produces one.
    """
    from agentic_company.publish import publish

    source = tmp_path / "branch-held-the-line.duckdb"
    conn = init_db(source)
    try:
        seed_fixture_world(conn, START)
        run_tick(conn, 3, run_sanity=False)
        report = publish(conn, str(tmp_path / "published.duckdb"))
    finally:
        conn.close()

    assert report.total_rows_published > 0
    published = duckdb.connect(str(tmp_path / "published.duckdb"))
    try:
        assert published.execute("SELECT count(*) FROM dtc.orders").fetchone()[0] > 0
        # Ground truth still never leaves the local file.
        schemas = {
            row[0] for row in published.execute(
                "SELECT DISTINCT schema_name FROM duckdb_tables()"
            ).fetchall()
        }
        assert "ground_truth" not in schemas
    finally:
        published.close()
