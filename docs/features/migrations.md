# Lint DDL and migrations: `gulliver lint --migrations`

`gulliver lint` reads queries. A migration file is DDL, so until now every statement in it was "not a read,
skipped". The migration rules (GM001-GM012) read those statements and report the patterns that take a table
offline or lose data: a lock held for the whole rewrite, an index built while writes wait, a column that readers
still use. Nothing is run; the SQL is only parsed.

## Commands

```bash
gulliver lint migrations/                       # files that look like migrations get the rules by themselves
gulliver lint db/ --migrations                  # every file, findings at full severity
gulliver lint --migrations --dialect postgres "ALTER TABLE orders ADD COLUMN region text NOT NULL"
gulliver lint --migrations --metadata -c prod -f 0007_orders.sql   # rank by real table size
gulliver rules --family migration               # the rule list (also --family dbt, scale, all)
```

MCP: `gulliver_migration_lint(sql, dialect=null, connection=null)`. With a connection the table sizes come from
metadata (free); no query runs.

## When the rules run

| Setting | What happens |
| --- | --- |
| nothing (default, `[lint] migrations = "auto"`) | Only files named or filed like a migration are checked: a `migrations/`, `migration/`, `migrate/`, `db_migrations/`, `schema_migrations/`, `alembic/`, `flyway/`, `liquibase/` or `changelogs/` folder, or a file name such as `V3__add_region.sql`, `0007_orders.sql`, `20261204_x.sql`, `x.up.sql`. Findings are capped at `warn`, so a lint run that passed before still passes. |
| `--migrations` or `[lint] migrations = "on"` | Every file is checked and errors count for `--fail-on`. |
| `[lint] migrations = "off"` | Never. |

`[lint] disable`, `severity` and `-- gulliver: disable=GM003` comments work for GM rules like for GV rules.

## Rules

| Rule | Name | Default | What it finds |
| --- | --- | --- | --- |
| GM001 | add-not-null-without-default | error | `ADD COLUMN ... NOT NULL` without a `DEFAULT`: fails as soon as the table has rows |
| GM002 | index-not-concurrent | warn | `CREATE INDEX` / `DROP INDEX` without `CONCURRENTLY` (Postgres) |
| GM003 | drop-column | warn | a dropped column: readers break and the data is gone |
| GM004 | drop-table | warn | a dropped table or schema |
| GM005 | column-type-change | warn | a type change: a full rewrite under an exclusive lock on most engines |
| GM006 | not-idempotent | info | no `IF EXISTS` / `IF NOT EXISTS`: a retry of a half-applied migration fails |
| GM007 | set-not-null | warn | `SET NOT NULL` scans the table under an exclusive lock (Postgres) |
| GM008 | constraint-validates-under-lock | warn | `FOREIGN KEY` / `CHECK` without `NOT VALID`, or `UNIQUE` / `PRIMARY KEY` built inside `ALTER TABLE` (Postgres) |
| GM009 | rename | warn | a renamed table or column |
| GM010 | long-transaction | warn | one transaction locks several existing tables, or mixes DDL with a backfill |
| GM011 | concurrently-in-transaction | error | `CREATE/DROP INDEX CONCURRENTLY` inside `BEGIN ... COMMIT` (Postgres): it fails |
| GM012 | full-table-write | warn | `UPDATE` / `DELETE` without `WHERE`, or `TRUNCATE` |

The Postgres-only rules (GM002, GM007, GM008, GM011) run when the dialect is `postgres`. A table created in the
same migration is empty, so the lock rules skip it.

## Example

```text
$ gulliver lint migrations/ --dialect postgres
migrations/0007_orders.sql:2:1: warn GM001 add-not-null-without-default: orders: new column region is NOT NULL and has no DEFAULT, so the statement fails when the table has rows
    fix: Add the column nullable (or with a DEFAULT), backfill it in batches, then set NOT NULL.
migrations/0007_orders.sql:3:1: warn GM002 index-not-concurrent: orders: CREATE INDEX orders_region_idx without CONCURRENTLY blocks writes while the index is built
    fix: Use CREATE INDEX CONCURRENTLY / DROP INDEX CONCURRENTLY, outside a transaction.
migrations/0007_orders.sql:4:1: warn GM003 drop-column: orders: drops column legacy_code
    fix: Check the readers first (gulliver_impact table.column), stop writing the column, then drop it in a later release.
```

GM001 is an error; here it shows as `warn` because the file was found by its path (auto mode). With
`--migrations` it is an error and the run exits 2. The summary line still counts the statements as "not a read,
skipped": that is the query lint, which has nothing to say about DDL.

## Ranked by table size

With table metadata (`--metadata`, or `connection` over MCP) each finding carries `table_rows`, and the rules
whose cost grows with the table (index builds, rewrites, validations, full-table writes) change severity: `error`
from 1,000,000 rows, `info` under 10,000 rows. Findings are sorted with the biggest table first. A table the
migration names in quotes (`"Order"`, `app."odd.name"`) is looked up as that exact table.

## Limits

- Static: it knows the statement, not your engine version. Postgres 11+ adds a column with a constant default
  without a rewrite, and Gulliver does not flag that; it does not know about engine-specific online DDL either.
- A statement sqlglot cannot parse is listed under `unchecked`, never reported as clean.
- It does not run, apply or order migrations.
