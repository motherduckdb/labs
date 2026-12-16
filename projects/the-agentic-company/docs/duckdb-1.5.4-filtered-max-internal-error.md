# DuckDB 1.5.4 filtered `MAX` internal error

Investigated on 2026-08-01 against `main` commit
`543fe47c6a1fc07b6f54ece73cd898ca850cd804`, using the repository's locked
DuckDB 1.5.4 Python wheel on Darwin 24.6.0 arm64 / Python 3.12.13.

## Verdict

This is a legitimate DuckDB optimizer bug, not expected SQL behavior and not
an application constraint violation.

The application runs this query in `cooldown_until`:

```sql
SELECT max(decided_date)
FROM wholesale.account_prospects
WHERE status = 'won';
```

Before the first win, the correct result is one row containing `NULL`. In
DuckDB 1.5.4, running it after an uncommitted insert into the same table can
instead abort the transaction with:

```text
INTERNAL Error: Attempted to access index 0 within vector of size 0
```

The attached trace contains
`StatisticsPropagator::TryExecuteAggregates`, `LogicalAggregate`, and
statistics propagation in the same order as the upstream report. The other
symbol names and offsets vary with the optimized Python wheel.

Upstream evidence:

- [DuckDB issue #23294](https://github.com/duckdb/duckdb/issues/23294) reports
  the identical error and optimizer stack for a filtered `MIN`/`MAX` whose
  qualifying row-group statistics are empty.
- [DuckDB issue #23516](https://github.com/duckdb/duckdb/issues/23516)
  explicitly confirms that #23294 is still reproducible on 1.5.4.
- [DuckDB PR #23517](https://github.com/duckdb/duckdb/pull/23517) fixes the
  faulty source path by returning when `partition_stats.empty()` and adds an
  `issue_23294.test` regression test.
- [DuckDB 1.5.5's release announcement](https://duckdb.org/2026/07/22/announcing-duckdb-155)
  lists #23517 under “Crashes and Internal Errors” as the fix for a crash when
  row groups are filtered. The project currently pins `duckdb<1.5.5`, so the
  application-level query rewrite is appropriate until that pin can move.
- DuckDB's [internal-error documentation](https://duckdb.org/docs/current/dev/internal_errors)
  says internal errors are bugs that should never happen; they are not an
  expected empty-result condition.

## App-shaped minimal reproducer

Run from the repository root. This uses only three columns from the real
`wholesale.account_prospects` table and reproduces the transaction shape of the
weekly Sales path: insert an offered prospect, then read the latest win before
commit.

```bash
.venv/bin/python - <<'PY'
import duckdb

AGGREGATE = """
SELECT max(decided_date)
FROM wholesale.account_prospects
WHERE status = 'won'
"""

ORDERED = """
SELECT decided_date
FROM wholesale.account_prospects
WHERE status = 'won' AND decided_date IS NOT NULL
ORDER BY decided_date DESC
LIMIT 1
"""


def run(label, query, primary_key=True):
    conn = duckdb.connect()
    conn.execute("CREATE SCHEMA wholesale")
    pk = " PRIMARY KEY" if primary_key else ""
    conn.execute(
        "CREATE TABLE wholesale.account_prospects ("
        f"prospect_id VARCHAR{pk}, "
        "status VARCHAR NOT NULL, "
        "decided_date DATE)"
    )

    if label == "aggregate/pk":
        print(
            "explicit indexes:",
            conn.execute(
                "SELECT index_name FROM duckdb_indexes() "
                "WHERE table_name = 'account_prospects'"
            ).fetchall(),
        )
        print(
            "table index metadata:",
            conn.execute(
                "SELECT has_primary_key, index_count FROM duckdb_tables() "
                "WHERE table_name = 'account_prospects'"
            ).fetchall(),
        )

    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO wholesale.account_prospects "
        "VALUES ('PRO-20260105', 'offered', NULL)"
    )
    try:
        print(f"{label}:", conn.execute(query).fetchall())
    except Exception as exc:
        print(f"{label}:", type(exc).__name__, str(exc).splitlines()[0])
    try:
        conn.execute("ROLLBACK")
    except duckdb.Error:
        pass
    conn.close()


print("DuckDB", duckdb.__version__)
run("aggregate/pk", AGGREGATE)
run("ordered/pk", ORDERED)
run("aggregate/no-pk", AGGREGATE, False)
run("ordered/no-pk", ORDERED, False)
PY
```

Observed output:

```text
DuckDB 1.5.4
explicit indexes: []
table index metadata: [(True, 1)]
aggregate/pk: InternalException INTERNAL Error: Attempted to access index 0 within vector of size 0
ordered/pk: []
aggregate/no-pk: InternalException INTERNAL Error: Attempted to access index 0 within vector of size 0
ordered/no-pk: []
```

The no-primary-key case proves that the implicit primary-key index is not
required to trigger the failure. The ordered query returns no rows, which the
Python caller maps to `None`; with wins present, descending order plus
`LIMIT 1` returns the same latest non-null date as `MAX`.

For an independent storage/row-group reproducer, the exact 368,640-row SQL in
[upstream issue #23294](https://github.com/duckdb/duckdb/issues/23294)
was also executed locally on 1.5.4. The aggregate raised the same
`InternalException`; replacing it with `ORDER BY date_col ASC LIMIT 1`
returned `[]`. That upstream table has no explicit or constraint-backed index.

## Index and constraint audit

At the investigated `main` commit:

- The production schema under `src/` defines no explicit `CREATE INDEX` or
  `CREATE UNIQUE INDEX` statements.
- [`wholesale.account_prospects`](https://github.com/motherduckdb/the-agentic-company/blob/543fe47c6a1fc07b6f54ece73cd898ca850cd804/src/agentic_company/db/schema.sql#L226-L242)
  defines `prospect_id VARCHAR PRIMARY KEY`. `status` is only `NOT NULL`, and
  `decided_date` is nullable. Neither query column is primary-keyed or unique.
- On the actual schema, `duckdb_indexes()` returned `[]`, while
  `duckdb_constraints()` reported `PRIMARY KEY(prospect_id)`. This is not a
  contradiction: DuckDB documents that
  [`duckdb_indexes()` lists explicit secondary indexes only](https://duckdb.org/docs/current/sql/meta/duckdb_table_functions#duckdb_indexes),
  while primary-key and unique constraints are represented through constraint
  metadata. `duckdb_tables().index_count` reports the implicit index.
- DuckDB automatically creates an ART index for each `PRIMARY KEY` or `UNIQUE`
  constraint, so this table has one implicit ART index on `prospect_id`.
  [DuckDB's constraint documentation](https://duckdb.org/docs/current/sql/constraints#primary-key-and-unique-constraint)
  confirms this behavior. A primary key already enforces uniqueness, so adding
  a separate `UNIQUE(prospect_id)` constraint would be redundant.
- DuckDB also automatically maintains zonemaps (min-max indexes) for columns of
  general-purpose types. Its
  [indexing guide](https://duckdb.org/docs/current/guides/performance/indexing)
  says those statistics participate in predicate pushdown and aggregate
  computation. Those automatic partition statistics—not the ART primary-key
  index—are the structure involved in this optimizer defect.

Adding `UNIQUE` to `status` or `decided_date` would be incorrect: many prospects
can share a status or decision date, and `decided_date` is intentionally null
until resolution. Adding an ordinary ART index would not repair the optimizer
bug either. DuckDB documents that ART indexes do not improve aggregation or
sorting, and `status = 'won'` is not the highly selective point lookup for which
an ART scan is intended.

## Recommended resolution

Use the ordered lookup while DuckDB 1.5.4 remains required:

```sql
SELECT decided_date
FROM wholesale.account_prospects
WHERE status = 'won' AND decided_date IS NOT NULL
ORDER BY decided_date DESC
LIMIT 1;
```

This avoids the faulty `MIN`/`MAX` statistics-propagation path, preserves the
business semantics, and was verified on both the app-shaped and upstream
reproducers. Upgrade to DuckDB 1.5.5 or newer when the MotherDuck compatibility
constraint allows it; the rewrite can safely remain afterward.
