# `gulliver explain`: the query plan as findings, and index candidates

**The problem.** An estimate says a query is expensive; the plan says why. But a raw `EXPLAIN` is a tree an agent
has to interpret on its own, and `EXPLAIN ANALYZE` runs the query. `gulliver explain` reads the plan once (the same
`EXPLAIN` the estimate uses, so there is no second call), turns it into findings with a next step, and runs
`EXPLAIN ANALYZE` only when the budget gate would let `gulliver run` run the query right now.

```bash
gulliver explain "SELECT ... FROM orders WHERE customer_id = 42"
gulliver explain -f query.sql --json           # for agents and scripts
gulliver explain "SELECT ..." --analyze        # measured rows and spills; executes the query inside the gate
gulliver explain "SELECT ..." --no-indexes
```

MCP: `gulliver_explain` (arguments `sql`, `connection`, `analyze`, `indexes`). Engines: DuckDB and Postgres. On
BigQuery and Snowflake the result says the plan is not read there; lint, estimate and index candidates still work.

## Findings

| Rule | Name | Fires when | Evidence |
|---|---|---|---|
| GX001 | seq-scan-on-big-table | a filter keeps at most 20% of a table of 100,000+ rows, and the table is read in full | estimated, or measured with analyze |
| GX002 | sort-or-hash-spills | a sort or hash went to disk (analyze), or is estimated above `work_mem` (Postgres) or 1,000,000 rows | measured = warn, estimated = info |
| GX003 | row-misestimate | the planner's row count is 10x or more off the measured one (analyze only) | measured |
| GX004 | cross-join | a join without a condition | estimated or measured |
| GX005 | nested-loop-large-inputs | a row-by-row join whose two inputs multiply to 10,000,000+ comparisons | estimated or measured |

Each finding has `rule`, `name`, `severity`, `evidence` (`estimated` or `measured`), `node` (id and operator in the
`plan` list), `message`, `next_step`, and `related_lint` when a lint rule is about the same thing (GV003 for
GX004, GV008 for GX005; other rules only when that lint rule fired on this SQL).

The result also has `executed` (true or false), `plan_source` (which EXPLAIN was read), `plan` (a flat list of at
most 200 nodes; `plan_nodes_omitted` counts the rest), the usual `estimate`, `lint` and `gate`, and a `receipt_id`.

## When `--analyze` runs

`EXPLAIN ANALYZE` executes the query. It runs only for a SELECT that `gulliver run` could run now: not blocked,
not waiting for a rehearsal or a human approval, inside the per-query and daily budget. It runs with the budget's
runtime limit, counts in the spend ledger and the runaway guard, and returns the plan, never rows. When it is
refused, `analyze.ran` is false, `analyze.reason` says why, and the findings come from the plain EXPLAIN.

## Index advisor

`indexes` lists candidates read from the SQL: equality filter columns first, then join keys, then one range
column, or the `ORDER BY` columns of a query with `LIMIT`. Tables under 10,000 rows and column lists an existing
index already starts with are skipped (and named in `notes`). A filter that wraps the column in a function gets
a note instead of a candidate: rewrite the filter first (lint GV005).

- **`evidence: "heuristic"`**: read from the SQL only. Not tested.
- **`evidence: "confirmed"` / `"not_confirmed"`**: Postgres with the [hypopg](https://github.com/HypoPG/hypopg)
  extension. Gulliver creates the index as a hypothetical one (session memory only, reset afterwards), plans the
  query again and reports the planner cost before and after. Confirmed means the plan uses the index and the
  planner cost drops by at least 5%. Planner cost units are not time or money.
- On Snowflake a candidate is a `CLUSTER BY` statement, on BigQuery a note about clustering fields.

`priced` comes from the history: in `gulliver explain`, the calls, cost and runtime of this query shape in
Gulliver's receipts of the last 30 days; in `gulliver top --indexes` (MCP `indexes: true`), the share of the
whole workload spent by the queries a candidate could help. That share is an upper bound for the saving, not a
prediction. Gulliver never creates an index: the `ddl` is for a human to review, since an index slows writes.

## Limits

- Plan nodes quote parts of the SQL (`filter`, `condition`, `sort_key`). Secret-shaped text in them, including
  your own `[policy.patterns]` of kind `secret`, is masked like in a result preview, with a note.
- Over MCP a cancelled `analyze` call stops the query on DuckDB.
- The thresholds are fixed numbers, not tuned per database.
- GX002 on DuckDB is estimate-only: its profile does not report spills.
- Postgres behaviour is tested against plans in the `EXPLAIN (FORMAT JSON)` shape and a fake connection for
  hypopg; the live Postgres suite does not cover it yet.
- The index heuristic reads one query at a time; it does not weigh write cost or index size.
