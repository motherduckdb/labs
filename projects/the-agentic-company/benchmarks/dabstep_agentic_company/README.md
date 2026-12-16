# Agentic Company DABstep

This is a 40-task seed benchmark that applies the design of
[DABstep: Data Agent Benchmark for Multi-step Reasoning](https://arxiv.org/abs/2506.23719)
to the generated Agentic Company dataset.

The benchmark contains 10 business-analysis topics. Every topic has one Easy task and three Hard
tasks. Easy tasks are single-table sanity checks. Hard tasks are decision-oriented analyses that
require several operations: selecting the right event dates, resolving revisions or effective
terms, building cohorts, crossing business domains, avoiding double counts, reconstructing
lifecycles, or auditing JSON evidence against source documents. All answers are objective factoids:
a number, a concise string, a comma-separated list, or a compact colon-delimited compound answer.

Version 0.3 deliberately separates business context from query plans. The manual reads like an
internal analyst handbook: it explains system authority, lifecycle semantics, and operational
caveats, but does not provide a heading-and-formula lookup for each task. Hard questions must
synthesize those policies with the database schema and the records in the pinned snapshot.

Version 0.3 invalidates the earlier 0.2 gold set. A full semantic audit found several queries whose
date, accounting, or event-time choices contradicted the operating system even when the snapshot
happened to preserve the same winner. Every task now has a private semantic contract, and the
high-risk boundaries have synthetic regression coverage.

Version 0.3.1 makes the evaluation bundle self-contained around one database share and one guide.
It also makes AC-014's per-pair precision and AC-027's day-1-through-day-30 boundary explicit.

## Files

- `questions.jsonl` — machine-readable tasks and gold answers.
- `questions.md` — the same 40 tasks in a human-reviewable catalog.
- `manual.md` — shared operating context, source authority, lifecycle semantics, and reporting
  conventions.
- `contracts.jsonl` — private per-task population, time, authority, measure, aggregation, ranking,
  output, and pinned-gold contracts. It is not model context.
- `manifest.json` — topic list, counts, context bundle, cutoff, source-database SHA-256, and
  excluded schemas.
- `generate.py` — authoritative SQL derivations and structural validation.

Generate and validate the artifacts with:

```sh
uv run python benchmarks/dabstep_agentic_company/generate.py
```

## Standalone evaluation setup

An evaluation needs three inputs:

1. `questions.jsonl`, or a public copy with the `answer` field removed.
2. `manual.md` as the model's only documentation guide.
3. The pinned Agentic Company MotherDuck share attached under the expected catalog name.

Attach the data before starting the SQL tool or MCP server so catalog, schema, table, and column
discovery all see the same database:

```sql
ATTACH 'md:_share/agentic_company_snapshot_share/6b172abb-d377-4f0f-9a8a-d0ac199e074d'
AS agentic_company_snapshot;
```

The attached catalog is `agentic_company_snapshot`; for example, a fully qualified relation is
`agentic_company_snapshot.catalog.skus`. A quick visibility check is:

```sql
SELECT count(*)
FROM agentic_company_snapshot.catalog.skus;
```

For each task, provide the model with the record's `question` and `guidelines`, make `manual.md`
available as the single shared guide, and give it SQL discovery/query tools connected to the
attached share. Keep `answer`, `contracts.jsonl`, `generate.py`, and the canonical SQL private.
`answer_criteria` is scorer-side metadata. Do not mount the repository's architecture documents,
game guide, schema source, or other implementation files as model context.

The share contains records through **2026-07-31**. The `ground_truth` and `sim` schemas remain
outside the analyst information boundary and must not be exposed through evaluation tools.

## Task schema

Each JSONL record contains:

- `task_id`, `topic_id`, `topic`, and `level`.
- `question` — the analytical task.
- `guidelines` — exact output instructions in DABstep's factoid style, including the
  `Not Applicable` fallback.
- `answer_criteria` — expected answer type and shape, delimiter/order behavior, normalization,
  precision, and numeric tolerance.
- `answer` — the gold answer computed from the snapshot.
- `snapshot_cutoff`, `context_files`, and `source_tables` — grounding and provenance metadata.

The generation script requires every SQL derivation to return exactly one scalar answer and checks
that every answer matches its declared shape, including compound answers. It also checks the
10 × (1 Easy + 3 Hard) distribution, enforces one complete semantic contract for every task,
requires every declared source table to appear in that contract's authority section, verifies the
generated answer against the contract's pinned gold, and rejects restricted schemas. SQL and
contracts are private executable provenance; neither is mounted as model context during evaluation.

## Reproducing the gold set

The checked-in gold answers were generated from `data/company_for_analysis.duckdb`. That local
file is an authoring and reproducibility input; evaluators using the MotherDuck share do not need
to copy it. Its exact byte count and SHA-256 are pinned in `manifest.json`.

The `ground_truth` and `sim` schemas are deliberately excluded. Those schemas contain private
agent/DM information and runtime state that a third-party analyst would not receive. Gold answers
are derived only from the public ERP, operational, finance, commercial, HR, communications, and
workflow surfaces.

Generation refuses a database whose latest public P&L date differs from the declared cutoff. The
generated `context_files` metadata lists only `manual.md`, matching the standalone model-context
boundary above.

## Evaluation contract

The answer contract follows DABstep's hybrid-scoring principles:

- Numbers are compared numerically using the task's declared tolerance; display precision is
  stated in `guidelines`.
- Strings are lowercased, trimmed, stripped of semantically irrelevant punctuation/extra spaces,
  and may use a high fuzzy-match threshold for minor typos.
- Lists are comma-separated without brackets, require the exact element count, and are
  order-insensitive unless `order_sensitive` is explicitly true.
- Compound answers compare normalized label components and numeric components separately.

This seed artifact intentionally includes gold answers for review and iteration. A leaderboard
release should split the file into public tasks and a private answer key, while retaining
`generate.py` in the private evaluation package.

## Topic coverage

1. Product portfolio and unit economics
2. DTC customers and realized revenue
3. Marketing efficiency and planning
4. Wholesale account performance
5. Inventory availability and demand cover
6. Procurement and supplier risk
7. Customer experience and product quality
8. Financial health and cash conversion
9. Workforce and operating capacity
10. ERP controls and auditability
