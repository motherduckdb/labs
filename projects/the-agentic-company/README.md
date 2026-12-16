# The Agentic Company

A turn-based business simulation of a fictional consumer-products brand, where one sim-day is one
turn. Seven LLM department-head agents run the company from dashboards and memos, while a single
chaotic-aligned "market" agent plays every external counterparty — retail buyers, suppliers, the
bank, aggregate demand — and stress-tests them. Agents set effective-dated policies or submit
discrete business commands; a deterministic seeded engine supplies physical and scheduled events.
Workflow owners turn accepted inputs into day-by-day business documents, inventory effects, and
balanced journals in DuckDB, so the dataset stays statistically plausible while the narrative stays
emergent. Material decisions and exceptions form a sanitized public causal trail. Model rationale,
hidden market causes, and unrestricted payloads remain in a private ground-truth log excluded from
the published data, so a third-party analyst agent can later be scored on how well it explains what
happened from observable evidence.

## ERP fabric

The simulation uses one in-process, modular ERP and one DuckDB database per timeline. Master data,
current-state documents, and the general ledger are authoritative; snapshots, KPIs, role briefings,
and MotherDuck are projections. A document has one lifecycle owner, and its operational, audit,
inventory, and accounting consequences commit in the same simulated-day transaction.

The authoritative [ERP fabric architecture contract](docs/architecture/erp-fabric.md) defines the
table classification, document ownership, procure-to-pay and order-to-cash graphs, posting rules,
agent feedback, and publishing boundary. The [ERP fabric plan](docs/erp-fabric-plan.md) is retained
as migration history.

## Getting started

```sh
uv sync
uv run sim init              # empty database, schema applied
uv run sim genesis           # invent the company, then backfill 18 months of history
uv run sim tick --days 7
```

`sim genesis` runs two structured CEO calls to invent the brand, its product
platforms, suppliers, retail placements, org chart and opening balance sheet,
seeds all of that, then runs the real daily engine rules-only from 18 months
back to the eve of day one — so day-one dashboards have a real last year behind
them. It needs `OPENROUTER_API_KEY`, and takes a couple of minutes. It also
re-derives the purchasing thresholds in `config.toml` from the company it
invented, because those defaults describe the fixture company and nothing else.

Genesis replaces the existing company in the selected database. Before seeding
the opening position, it clears every prior master, operational, lifecycle,
decision, publishing, and simulation-state row. Only provider compatibility
caches and the audit rows from the current Genesis interview survive. Use
`sim branch` or copy the database first if the existing timeline must be kept.

Pass `--save-profile out.json` to keep the generated company, and
`--profile-file out.json` to replay it without calling the model — that is how
the runs are made reproducible, and how the tests run offline.

Both `sim genesis` and `sim tick` take `--verbose` (`-v`), which streams every
agent conversation — prompt, reply, and any validation retries — to stderr as
it happens. It is console-only sugar: the same conversation is always recorded
in `ground_truth.llm_calls` whether or not anyone is watching.

For the business narrative without the diagnostic traffic, pass
`sim tick --leadership`. After each day commits, it prints the CEO's complete
monthly summary and rationale plus the complete quarterly CEO memo and Board
response. Nothing in this feed is clipped. Combine it with `--quiet` to hide
the per-day KPI heartbeat while keeping the leadership commentary.

To exercise the daily engine without an API key, seed the development fixture
company and pass `--no-agents` when ticking it forward. The checked-in
configuration enables agent turns by default.

```sh
uv run sim dev-seed          # test-fixture company: 10 SKUs, 2 factories, 2 retail accounts
uv run sim tick --no-agents --days 90  # deterministic; one transaction per sim-day
```

`sim.state.sim_date` is the last day that has been simulated, so consecutive
ticks continue where the previous one stopped. A sanity suite runs at the end of
every tick and reports to `sim.run_log` and stderr without aborting the run.

### Fast action-surface acceptance

Run the deterministic exception/action/ERP/feedback and replay regression gate
without calling a model:

```sh
UV_CACHE_DIR=/tmp/codex-uv-cache uv run pytest -q -m action_surface_acceptance
```

This is the fast inner-loop gate for typed business actions and persisted
outcomes. It complements, but does not replace, a clean live-agent simulation
when validating provider behavior and emergent multi-cadence decisions.

## Timelines: checkpoints and branching

At some turn the company will make a decision you disagree with. You can run it
again from that turn.

Before every day on which the agents decide something — Mondays, the monthly
S&OP, quarter boundaries — `sim tick` snapshots the whole database to
`runs/checkpoints/<run_id>/<sim_date>.duckdb`. Those are the only days worth
snapshotting, because they are the only days an LLM is consulted. Checkpoints
are a short debugging window: immediately after each write, the run retains
only its two newest snapshots. Month starts receive no special treatment.

```sh
uv run sim checkpoints                                  # what you can go back to
uv run sim branch --from 2027-03-01 --name held-the-line
uv run sim tick --db data/branch-held-the-line.duckdb --days 30
```

A branch is an independent DuckDB file. The original run is untouched and stays
the default target of every command; `--db` is how you point `tick`, `status`,
`publish` and `checkpoints` at a different timeline.

**What actually diverges.** Re-ticking from a checkpoint replays the *same*
physics seed, so the RNG streams are identical — the weather is the same. What
changes is that the agents and the DM are asked again and answer differently,
which is the whole point: you are re-running the decision, not the dice. If you
want the dice re-rolled too, `sim branch --branch-seed 12345` overrides the seed
in the branch's `sim.state`, and every physics stream moves with it.

You can branch from a checkpoint of a run that has already ended. The endgame
record is cleared on the branch, so a run that went bankrupt in Q6 can be
replayed from Q5 with different choices — which is the most obvious reason to
want the feature at all.

Each branch publishes to its own MotherDuck database, `<database>__<branch>`, so
two versions of the same company cannot overwrite each other's rows. `sim status`
shows the branch name, the run it forked from, and the day they parted.

This policy bounds checkpoint storage and supports near-term investigation, but
it deliberately gives up arbitrary historical branching. Once a checkpoint is
older than the newest two for its run, that decision point is no longer
available to `sim branch`. Current and branch databases, run logs, and other
artifacts are not part of checkpoint pruning.

To inspect or enforce the same policy across checkpoint directories from older
runs, use the maintenance command. It is a dry-run unless `--apply` is explicit;
it lists each eligible file and the total bytes, while reporting and preserving
malformed names and unexpected artifacts.

```sh
uv run sim prune-checkpoints          # report only; deletes nothing
uv run sim prune-checkpoints --apply  # delete eligible checkpoint files
```

## Required environment variables

- `OPENROUTER_API_KEY` — LLM calls for the simulation's agents, routed through OpenRouter.
- `motherduck_token` — publishing the dataset to MotherDuck.

## Publishing & live pacing

`sim publish` syncs every public schema to MotherDuck; `ground_truth` and `sim` never leave the
local timeline. Sync mode follows each table's lifecycle, not merely whether it has a `sim_date`.
Append-only tables with `sim_date` use the target's watermark and copy only newer rows. Mutable
lifecycle tables — orders, requests, invoices, bills, requisitions, support tickets, capex, and
similar records — are transactionally full-refreshed so later status, payment, fulfillment,
depreciation, and deletion changes converge. Small masters and other tables without `sim_date` are
also full-refreshed. The table-by-table authority and mode are specified in the
[architecture contract](docs/architecture/erp-fabric.md#complete-table-classification).

Running `publish` twice is safe: unchanged incremental tables move no rows, while authoritative
refreshes repair changed or deleted target rows without leaving a table partially replaced.

```sh
uv run sim publish                       # md:<motherduck.database> from config.toml
uv run sim publish --target md:some_other_db
uv run sim publish --target /tmp/local.duckdb   # any local file works too — handy for testing
uv run sim publish --full                # delete + reinsert every table, not just the delta
uv run sim publish --since 2026-06-01    # force a resync of everything after this date
uv run sim status                        # sim_date, phase, revenue MTD, cash, last publish watermark
```

`sim publish` refuses to run against an `md:` target without `motherduck_token` set, with a
friendly reminder rather than a DuckDB stack trace. Publish history (target, watermark, row counts)
is tracked in a small additive `sim.publish_log` table so `sim status` has something to read — it
plays no part in the incremental logic itself, which always trusts the target's own watermark and
is therefore self-healing if the target ever gets out of sync.