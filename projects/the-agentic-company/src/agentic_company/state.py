from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime
from typing import Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict

# `winding_down` is still a running simulation — the company trades, the agents
# decide, the ledger posts — but the ending is already fixed and every decision
# is being made on the way out. `ended` is the only phase the turn loop refuses.
Phase = Literal["genesis", "warmup", "live", "winding_down", "ended"]


class SimState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sim_date: date
    seed: int
    phase: Phase
    company_profile: dict[str, Any] = {}
    started_at: datetime | None = None
    updated_at: datetime | None = None
    # Timeline identity. `run_id` names this database's timeline; the three
    # branch fields are set only on a database created by `sim branch` and say
    # which run it was cut from and on which day it stopped agreeing with it.
    run_id: str | None = None
    branch_name: str | None = None
    parent_run_id: str | None = None
    diverged_at: date | None = None

    @property
    def is_branch(self) -> bool:
        return self.branch_name is not None


def new_run_id(
    *,
    sim_date: date,
    seed: int,
    namespace: str = "root",
) -> str:
    """Return a stable ID derived from a timeline's reproducible inputs.

    A run ID crosses the public audit boundary through ``workflow.events``.
    Deriving the root timeline from its simulation clock and seed means two
    executions of the same scenario publish the same causal spine. A branch
    adds its parent, divergence date, and name through ``namespace``.
    """
    identity = f"{sim_date.isoformat()}|{seed}|{namespace}".encode()
    digest = hashlib.sha256(identity).hexdigest()[:12].upper()
    return f"RUN-{sim_date:%Y%m%d}-{digest}"


def read_state(conn: duckdb.DuckDBPyConnection) -> SimState | None:
    row = conn.execute(
        "SELECT sim_date, seed, phase, company_profile, started_at, updated_at, "
        "       run_id, branch_name, parent_run_id, diverged_at "
        "FROM sim.state WHERE id = 1"
    ).fetchone()
    if row is None:
        return None
    return SimState(
        sim_date=row[0],
        seed=row[1],
        phase=row[2],
        company_profile=json.loads(row[3]) if row[3] else {},
        started_at=row[4],
        updated_at=row[5],
        run_id=row[6],
        branch_name=row[7],
        parent_run_id=row[8],
        diverged_at=row[9],
    )


def init_state(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    seed: int,
    phase: Phase = "genesis",
    company_profile: dict[str, Any] | None = None,
    run_id: str | None = None,
    branch_name: str | None = None,
    parent_run_id: str | None = None,
    diverged_at: date | None = None,
) -> SimState:
    now = datetime.now()
    state = SimState(
        sim_date=sim_date,
        seed=seed,
        phase=phase,
        company_profile=company_profile or {},
        started_at=now,
        updated_at=now,
        run_id=run_id or new_run_id(sim_date=sim_date, seed=seed),
        branch_name=branch_name,
        parent_run_id=parent_run_id,
        diverged_at=diverged_at,
    )
    conn.execute("DELETE FROM sim.state WHERE id = 1")
    conn.execute(
        "INSERT INTO sim.state "
        "(id, sim_date, seed, phase, company_profile, started_at, updated_at, "
        " run_id, branch_name, parent_run_id, diverged_at) "
        "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            sim_date, seed, phase, json.dumps(company_profile or {}), now, now,
            state.run_id, branch_name, parent_run_id, diverged_at,
        ],
    )
    return state


def write_state(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date | None = None,
    phase: Phase | None = None,
    company_profile: dict[str, Any] | None = None,
    seed: int | None = None,
) -> SimState:
    current = read_state(conn)
    if current is None:
        raise RuntimeError("sim.state is empty — run `sim init` first.")
    if sim_date is not None:
        current.sim_date = sim_date
    if phase is not None:
        current.phase = phase
    if company_profile is not None:
        current.company_profile = company_profile
    if seed is not None:
        # Only `sim branch --branch-seed` moves this: changing the seed mid-run
        # would break the reproducibility guarantee for every day already
        # simulated.
        current.seed = seed
    current.updated_at = datetime.now()
    conn.execute(
        "UPDATE sim.state SET sim_date = ?, phase = ?, company_profile = ?, "
        "seed = ?, updated_at = ? WHERE id = 1",
        [
            current.sim_date,
            current.phase,
            json.dumps(current.company_profile),
            current.seed,
            current.updated_at,
        ],
    )
    return current


def advance_state_date(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Advance only the simulation clock after a successful daily commit.

    The daily engine already read and validated the singleton state before it
    began. Updating only these two columns preserves any phase, profile, or seed
    changes made by hooks during the day and avoids re-reading and parsing the
    full JSON/Pydantic state on every tick.
    """
    conn.execute(
        "UPDATE sim.state SET sim_date = ?, updated_at = ? WHERE id = 1",
        [sim_date, datetime.now()],
    )


def set_phase(conn: duckdb.DuckDBPyConnection, phase: Phase) -> SimState:
    return write_state(conn, phase=phase)


def advance_date(conn: duckdb.DuckDBPyConnection, days: int = 1) -> SimState:
    from datetime import timedelta

    current = read_state(conn)
    if current is None:
        raise RuntimeError("sim.state is empty — run `sim init` first.")
    return write_state(conn, sim_date=current.sim_date + timedelta(days=days))


def append_run_log(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date | None,
    level: str,
    component: str,
    message: str,
    detail: dict[str, Any] | None = None,
) -> str:
    log_id = f"LOG-{uuid.uuid4().hex[:12]}"
    conn.execute(
        "INSERT INTO sim.run_log "
        "(log_id, sim_date, ts, level, component, message, detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            log_id,
            sim_date,
            datetime.now(),
            level,
            component,
            message,
            json.dumps(detail) if detail is not None else None,
        ],
    )
    return log_id


def transaction_is_usable(conn: duckdb.DuckDBPyConnection) -> bool:
    """Whether anything can still be written on this connection.

    A DuckDB error aborts the surrounding transaction: every subsequent
    statement raises `TransactionException: Current transaction is aborted`
    until someone rolls back. That matters inside an `except` block, because the
    first thing a handler wants to do is record *why* it failed — and if the
    failure was a database error, the run-log INSERT raises too. The real
    diagnosis is then replaced by a meaningless one, and a failure the handler
    was written to absorb escapes it instead.

    So handlers ask this before deciding to degrade. False means the transaction
    is dead and there is nothing to degrade *into*: re-raise the original
    exception and let the caller roll the day back against its true cause.
    """
    try:
        conn.execute("SELECT 1").fetchone()
    except duckdb.Error:
        return False
    return True
