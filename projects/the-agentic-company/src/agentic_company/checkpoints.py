"""Timeline checkpoints and branching.

The point of the whole feature is one sentence: *at some turn the company makes
a decision you do not like, and you want to run it again from that turn.*

A checkpoint is a complete copy of the database taken **before** a day on which
the agents decide anything — a Monday, the monthly S&OP, a quarter boundary.
Those are the only days a timeline can fork, because they are the only days an
LLM is consulted; the other ~300 days a year are deterministic physics and
replaying them changes nothing. Checkpoints are written on roughly 52 days a
sim-year rather than 365, and the debugging retention policy keeps only the two
newest snapshots for each run.

`sim branch` copies one of those files, stamps the new database with its own
`run_id` and a pointer back to the run and day it came from, and from then on the
two timelines are independent databases that never touch each other.

**On copy consistency.** The simulation holds an open write connection, so
copying the file off disk means reasoning about the WAL and about whether a
transaction is in flight. This module does not do that. It issues DuckDB's own
`COPY FROM DATABASE ... TO ...` through the live connection, which is a logical
copy inside DuckDB's transaction — consistent by construction, indifferent to
the WAL, and it compacts as it goes (a 123MB database checkpoints to 88MB in
under a second). The hook still runs at the day boundary, outside `run_tick`'s
per-day transaction, because `ATTACH` cannot run inside one.

**On what actually diverges.** Re-ticking from a checkpoint replays the same
physics seed, so the RNG streams are identical. The divergence comes from the
agents and the DM, who are asked again and answer differently — which is the
point of the feature. `sim branch --branch-seed N` additionally overrides the
seed in the branch's `sim.state`, which re-rolls every physics stream too.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import duckdb

from agentic_company.config import Settings
from agentic_company.engine.simtime import is_first_monday, is_monday, is_quarter_start
from agentic_company.state import append_run_log, init_state, new_run_id, read_state

CHECKPOINT_SUFFIX = ".duckdb"
CHECKPOINT_RETENTION = 2
BRANCH_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


class CheckpointError(RuntimeError):
    """A checkpoint could not be written, found, or branched from."""


# ---------------------------------------------------------------- agent days


def is_agent_day(sim_date: date) -> bool:
    """Would the LLM phases run on this day?

    Mirrors the three conditions in `simulation._run_one_day`. A day that
    consults no agent cannot fork a timeline, so it is not worth a snapshot.
    """
    return is_monday(sim_date) or is_first_monday(sim_date) or is_quarter_start(sim_date)


def agent_day_reason(sim_date: date) -> str:
    """Why this day is a decision point, for the checkpoint listing."""
    reasons = []
    if is_quarter_start(sim_date):
        reasons.append("quarter")
    if is_first_monday(sim_date):
        reasons.append("S&OP")
    if is_monday(sim_date):
        reasons.append("weekly")
    return "+".join(reasons) if reasons else "—"


# ---------------------------------------------------------------- paths


def run_root(settings: Settings, run_id: str) -> Path:
    return Path(settings.checkpoints.root) / run_id


def checkpoint_path(settings: Settings, run_id: str, sim_date: date) -> Path:
    return run_root(settings, run_id) / f"{sim_date.isoformat()}{CHECKPOINT_SUFFIX}"


def branch_path(settings: Settings, name: str) -> Path:
    return Path(settings.checkpoints.branch_path.format(name=name))


def validate_branch_name(name: str) -> str:
    """Branch names become both a filename and a MotherDuck database name."""
    cleaned = name.strip().lower()
    if not BRANCH_NAME_PATTERN.match(cleaned):
        raise CheckpointError(
            f"{name!r} is not a usable branch name. Use 1-40 characters of "
            "lowercase letters, digits, hyphen or underscore, starting with a "
            "letter or digit — the name becomes both a filename and a database name."
        )
    return cleaned


def publish_database(settings: Settings, branch_name: str | None) -> str:
    """The MotherDuck database a timeline publishes to.

    Branches get their own database so two timelines of the same company cannot
    quietly overwrite each other's rows — the auditor would be looking at a
    dataset that never happened.
    """
    if not branch_name:
        return settings.motherduck.database
    return f"{settings.motherduck.database}__{branch_name.replace('-', '_')}"


# ---------------------------------------------------------------- writing


def database_name(conn: duckdb.DuckDBPyConnection) -> str:
    """The name DuckDB gave the attached file, needed by COPY FROM DATABASE.

    Read rather than derived from the path: the name comes from the filename
    stem, so a file called `branch-what-if.duckdb` produces an identifier that
    needs quoting, and guessing it wrong is a confusing failure.
    """
    rows = conn.execute(
        "SELECT database_name FROM duckdb_databases() "
        "WHERE database_name NOT IN ('system', 'temp')"
    ).fetchall()
    if len(rows) != 1:
        raise CheckpointError(
            "expected exactly one attached database while checkpointing, found "
            f"{[r[0] for r in rows]}"
        )
    return rows[0][0]


def write_checkpoint(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    *,
    run_id: str | None = None,
) -> Path | None:
    """Snapshot the database as it stands before `sim_date` runs.

    Returns the path written, or None when checkpointing is off. Existing
    checkpoints for the same day are replaced, so re-running a day that was
    rolled back does not leave a stale snapshot behind.
    """
    if not settings.checkpoints.enabled:
        return None
    if run_id is None:
        state = read_state(conn)
        run_id = (state.run_id if state else None) or "unknown-run"

    target = _write_checkpoint_file(conn, settings, sim_date, run_id)
    prune(settings, run_id)
    return target


def _write_checkpoint_file(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    run_id: str,
) -> Path:
    """Write one snapshot; callers are responsible for immediate pruning."""

    target = checkpoint_path(settings, run_id, sim_date)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()

    source = database_name(conn)
    # `ck` is a fixed alias, and the path is the only interpolated value — it is
    # engine-controlled, built from config plus an ISO date.
    conn.execute(f"ATTACH '{target}' AS ck")
    try:
        conn.execute(f'COPY FROM DATABASE "{source}" TO ck')
    finally:
        conn.execute("DETACH ck")
    return target


def build_before_day_hook(settings: Settings, run_id: str | None = None):
    """A `run_tick(on_before_day=...)` hook that checkpoints agent days.

    Returns None when checkpointing is disabled, so the turn loop keeps its "no
    hook, no behaviour" property and a rules-only tick pays nothing for a
    feature it is not using.
    """
    if not settings.checkpoints.enabled:
        return None

    def before_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
        if not is_agent_day(sim_date):
            return
        resolved_run_id = run_id or _run_id_of(conn)
        path = _write_checkpoint_file(conn, settings, sim_date, resolved_run_id)
        pruned = prune(settings, resolved_run_id)
        append_run_log(
            conn, sim_date, "INFO", "checkpoint",
            f"checkpointed before {sim_date} ({agent_day_reason(sim_date)})",
            {"path": str(path), "pruned": pruned},
        )

    return before_day


def _run_id_of(conn: duckdb.DuckDBPyConnection) -> str:
    state = read_state(conn)
    return (state.run_id if state else None) or "unknown-run"


# ---------------------------------------------------------------- listing


@dataclass(frozen=True)
class CheckpointInfo:
    sim_date: date
    path: Path
    size_bytes: int
    run_id: str

    @property
    def reason(self) -> str:
        return agent_day_reason(self.sim_date)

    @property
    def size_mb(self) -> float:
        return self.size_bytes / 1e6


def list_checkpoints(settings: Settings, run_id: str) -> list[CheckpointInfo]:
    """Every checkpoint on disk for a run, oldest first."""
    root = run_root(settings, run_id)
    if not root.is_dir():
        return []
    found: list[CheckpointInfo] = []
    for path in sorted(root.glob(f"*{CHECKPOINT_SUFFIX}")):
        info = _checkpoint_info(path, run_id)
        if info is not None:
            found.append(info)
    return sorted(found, key=lambda c: c.sim_date)


def _checkpoint_info(path: Path, run_id: str) -> CheckpointInfo | None:
    """Parse an exact ISO-date checkpoint filename without guessing.

    Files that merely end in ``.duckdb`` are not necessarily checkpoints.  The
    strict shape check is shared by normal pruning and maintenance so malformed
    names are always preserved.
    """
    if path.is_symlink() or not path.is_file():
        return None
    try:
        when = date.fromisoformat(path.stem)
    except ValueError:
        return None
    if path.name != f"{when.isoformat()}{CHECKPOINT_SUFFIX}":
        return None
    try:
        size_bytes = path.stat().st_size
    except OSError:
        return None
    return CheckpointInfo(
        sim_date=when,
        path=path,
        size_bytes=size_bytes,
        run_id=run_id,
    )


def find_checkpoint(settings: Settings, run_id: str, sim_date: date) -> CheckpointInfo:
    for info in list_checkpoints(settings, run_id):
        if info.sim_date == sim_date:
            return info
    available = [str(c.sim_date) for c in list_checkpoints(settings, run_id)]
    raise CheckpointError(
        f"no checkpoint for {sim_date} in run {run_id}."
        + (
            f" Nearest available: {', '.join(_nearest(available, sim_date))}."
            if available
            else " No checkpoints have been written yet — checkpoints are taken "
            "before agent days, so tick at least as far as the first Monday."
        )
    )


def _nearest(available: list[str], target: date, count: int = 5) -> list[str]:
    return sorted(available, key=lambda s: abs((date.fromisoformat(s) - target).days))[:count]


# ---------------------------------------------------------------- pruning


def prune(settings: Settings, run_id: str) -> list[str]:
    """Delete all but the two newest valid checkpoints for one run."""
    keep_last = min(settings.checkpoints.keep_last, CHECKPOINT_RETENTION)
    everything = list_checkpoints(settings, run_id)
    surplus = len(everything) - keep_last
    if surplus <= 0:
        return []

    deleted: list[str] = []
    for info in everything[:surplus]:
        info.path.unlink(missing_ok=True)
        deleted.append(str(info.sim_date))
    return deleted


@dataclass(frozen=True)
class PreservedArtifact:
    """An entry under the checkpoint root that maintenance will not touch."""

    path: Path
    reason: str


@dataclass(frozen=True)
class CheckpointMaintenanceReport:
    """The files selected by a whole-tree checkpoint retention pass."""

    removable: tuple[CheckpointInfo, ...]
    preserved: tuple[PreservedArtifact, ...]

    @property
    def total_bytes(self) -> int:
        return sum(info.size_bytes for info in self.removable)


def plan_checkpoint_maintenance(settings: Settings) -> CheckpointMaintenanceReport:
    """Plan two-checkpoint retention across existing run directories.

    This function is always read-only. Only exact ``YYYY-MM-DD.duckdb`` regular
    files directly inside a run directory are eligible; malformed names,
    symlinks, nested directories, and every other artifact are reported and
    preserved.
    """
    root = Path(settings.checkpoints.root).absolute()
    if root.is_symlink():
        return CheckpointMaintenanceReport(
            (), (PreservedArtifact(root, "checkpoint root is not a regular directory"),)
        )
    if not root.exists():
        return CheckpointMaintenanceReport((), ())
    if not root.is_dir():
        return CheckpointMaintenanceReport(
            (), (PreservedArtifact(root, "checkpoint root is not a regular directory"),)
        )

    removable: list[CheckpointInfo] = []
    preserved: list[PreservedArtifact] = []
    try:
        root_entries = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        return CheckpointMaintenanceReport(
            (), (PreservedArtifact(root, f"could not inspect checkpoint root: {exc}"),)
        )

    for entry in root_entries:
        if entry.is_symlink() or not entry.is_dir():
            preserved.append(
                PreservedArtifact(entry, "unexpected entry at checkpoint root")
            )
            continue

        valid: list[CheckpointInfo] = []
        try:
            run_entries = sorted(entry.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            preserved.append(
                PreservedArtifact(entry, f"could not inspect run directory: {exc}")
            )
            continue

        for path in run_entries:
            info = _checkpoint_info(path, entry.name)
            if info is not None:
                valid.append(info)
                continue
            if path.suffix == CHECKPOINT_SUFFIX:
                reason = "malformed checkpoint filename; expected YYYY-MM-DD.duckdb"
            else:
                reason = "unexpected non-checkpoint artifact"
            preserved.append(PreservedArtifact(path, reason))

        valid.sort(key=lambda info: info.sim_date)
        removable.extend(valid[:-CHECKPOINT_RETENTION])

    return CheckpointMaintenanceReport(tuple(removable), tuple(preserved))


def apply_checkpoint_maintenance(
    settings: Settings, report: CheckpointMaintenanceReport
) -> tuple[CheckpointInfo, ...]:
    """Delete planned files that are still eligible, preserving each run's newest two."""
    candidates_by_run: dict[str, list[CheckpointInfo]] = {}
    for info in report.removable:
        candidates_by_run.setdefault(info.run_id, []).append(info)

    deleted: list[CheckpointInfo] = []
    for run_id, candidates in candidates_by_run.items():
        current = list_checkpoints(settings, run_id)
        still_removable = {
            info.path.absolute() for info in current[:-CHECKPOINT_RETENTION]
        }
        for info in candidates:
            if info.path.absolute() not in still_removable:
                continue
            try:
                info.path.unlink()
            except FileNotFoundError:
                continue
            deleted.append(info)
    return tuple(deleted)


# ---------------------------------------------------------------- branching


@dataclass(frozen=True)
class Branch:
    name: str
    path: Path
    run_id: str
    parent_run_id: str
    diverged_at: date
    seed: int
    publish_database: str


def create_branch(
    settings: Settings,
    *,
    source_run_id: str,
    from_date: date,
    name: str,
    branch_seed: int | None = None,
    overwrite: bool = False,
) -> Branch:
    """Copy a checkpoint into a new database that carries its own identity.

    The copy is a plain file copy, which is safe here in a way it is not during
    a tick: a checkpoint file has no open connection and nothing is writing to
    it.
    """
    branch_name = validate_branch_name(name)
    source = find_checkpoint(settings, source_run_id, from_date)
    target = branch_path(settings, branch_name)

    if target.exists() and not overwrite:
        raise CheckpointError(
            f"{target} already exists. Pick another --name, or pass --overwrite "
            "to replace that branch."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source.path, target)

    conn = duckdb.connect(str(target))
    try:
        state = read_state(conn)
        if state is None:
            raise CheckpointError(f"{source.path} has no sim.state — it is not a run database.")

        profile = dict(state.company_profile)
        # An ended run is one of the most interesting things to branch from: the
        # whole point may be to avoid the bankruptcy. Leaving the endgame record
        # in place would make the branch refuse to tick on its first day.
        removed_endgame = profile.pop("endgame", None)
        parent_run_id = state.run_id or source_run_id
        resolved_seed = branch_seed if branch_seed is not None else state.seed

        branch = Branch(
            name=branch_name,
            path=target,
            run_id=new_run_id(
                sim_date=state.sim_date,
                seed=resolved_seed,
                namespace=(
                    f"branch:{parent_run_id}:{from_date.isoformat()}:{branch_name}"
                ),
            ),
            parent_run_id=parent_run_id,
            diverged_at=from_date,
            seed=resolved_seed,
            publish_database=publish_database(settings, branch_name),
        )
        init_state(
            conn,
            state.sim_date,
            branch.seed,
            phase="live" if state.phase in ("ended", "winding_down") else state.phase,
            company_profile=profile,
            run_id=branch.run_id,
            branch_name=branch.name,
            parent_run_id=branch.parent_run_id,
            diverged_at=branch.diverged_at,
        )
        append_run_log(
            conn, state.sim_date, "INFO", "branch",
            f"branched {branch.name} from {branch.parent_run_id} at {from_date}",
            {
                "source": str(source.path),
                "seed": branch.seed,
                "reset_endgame": bool(removed_endgame),
                "publish_database": branch.publish_database,
            },
        )
    finally:
        conn.close()
    return branch


__all__ = [
    "BRANCH_NAME_PATTERN",
    "CHECKPOINT_RETENTION",
    "Branch",
    "CheckpointError",
    "CheckpointInfo",
    "CheckpointMaintenanceReport",
    "PreservedArtifact",
    "agent_day_reason",
    "apply_checkpoint_maintenance",
    "branch_path",
    "build_before_day_hook",
    "checkpoint_path",
    "create_branch",
    "database_name",
    "find_checkpoint",
    "is_agent_day",
    "list_checkpoints",
    "plan_checkpoint_maintenance",
    "prune",
    "publish_database",
    "run_root",
    "validate_branch_name",
    "write_checkpoint",
]
