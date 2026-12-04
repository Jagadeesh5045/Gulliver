# `gulliver verify-answer`: is the number right?

**The problem.** An agent's SQL rarely fails with an error. It fails with a confident, wrong number. The query
runs, the total looks plausible, and nobody sees that a join repeated every order once per order line, that an
inner join left out the orders with no customer, or that `NOT IN` over a list with one NULL kept nothing. Studies
of text-to-SQL errors name the same causes again and again: wrong joins, the wrong counting object, fan traps
and chasm traps that double count. A syntax check, a cost check or "it ran" cannot catch them, because the SQL
is valid. The usual answer is a semantic layer that stops the model from writing such joins. That only helps for
the metrics someone modelled first.

`gulliver verify-answer` takes the SQL the agent wrote, finds the traps in it, and **measures** each one on the
real data: how many rows a join repeats, how many rows it leaves out, how many NULLs a `NOT IN` list holds,
whether the answer has one row per grain, and whether its total matches a second, independent formulation. It
returns evidence the agent shows with the answer, and `status: fail` when the number must not be presented.

```bash
gulliver verify-answer "SELECT ..."
gulliver verify-answer -f answer.sql --grain region,month
gulliver verify-answer -f answer.sql --total revenue --against "SELECT SUM(amount) FROM orders"
gulliver verify-answer -f answer.sql --total revenue --expect 1863333.20 --tolerance 0.001 --json
```

MCP: `gulliver_verify_answer` (arguments `sql`, `connection`, `grain`, `total_column`, `expect_total`, `against`,
`tolerance`, `max_checks`). Prompt: `verified-answer` (write, preflight, verify, run, present with evidence).
Exit code `4` (and `status: fail`) means: do not present this number.

## A real run

On the demo database (`gulliver demo`: 5,000,000 events, 100,000 users), an agent answers "revenue per country
from users who put something in a cart" and filters with a join instead of `EXISTS`:

```console
$ gulliver --dsn demo.duckdb verify-answer "select u.country, sum(e.amount) as revenue from users u
    join events e on e.user_id = u.user_id
    join events p on p.user_id = u.user_id and p.event_type = 'cart'
    where e.event_type = 'buy' group by u.country"
fail: Do not trust this answer yet: 99,994 of 100,000 users u rows (>99.9%) match more than one events p row
(up to 32) in the main query, so SUM(e.amount) counts them up to 32 times (1,150,426 extra rows).

- Join u -> e ON u.user_id = e.user_id in the main query: each of the 1,249,610 events e rows meets at most one
  users u row per group, so SUM(e.amount) counts each row once.
- GA001 99,994 of 100,000 users u rows (>99.9%) match more than one events p row (up to 32) ...
  fix (GA001): Aggregate events p to one row per join value in a subquery or CTE before the join, or use EXISTS
  when events p only filters the rows. COUNT(DISTINCT ...) only fixes counts, not sums.

2 gated queries, $0.
```

With `EXISTS` instead, and a reconciliation against a second formulation:

```console
$ gulliver --dsn demo.duckdb verify-answer "select u.country, sum(e.amount) as revenue from users u
    join events e on e.user_id = u.user_id where e.event_type = 'buy'
    and exists (select 1 from events p where p.user_id = u.user_id and p.event_type = 'cart')
    group by u.country" --grain country --total revenue \
    --against "select sum(amount) from events where event_type = 'buy'
               and user_id in (select user_id from events where event_type = 'cart')"
ok: Every measured check passed.

- Join u -> e ON u.user_id = e.user_id in the main query: each of the 1,249,610 events e rows meets at most one
  users u row per group, so SUM(e.amount) counts each row once.
- Grain (country): 8 rows, one per value.
- Total of revenue: 62,486,108.8 matches the against query (62,486,108.8).
```

## The checks

| Rule | Name | Severity | What is measured |
|---|---|---|---|
| GA001 | join-fan-out | fail | rows of the table a `SUM`, `AVG`, `COUNT(col)` (or any aggregate a repeated row changes) reads that match more than one row on the other side of a join |
| GA002 | rows-counted-many-times | fail | `COUNT(*)` over a join where every table's rows repeat (chasm trap). Otherwise the evidence says which table's rows `COUNT(*)` counts |
| GA003 | inner-join-drops-rows | warn | rows of the aggregated table with no partner in an inner join (orphans), and how many of them have a NULL join value |
| GA004 | left-join-made-inner | warn | a `WHERE` condition on the optional side of an outer join that removes its NULL rows (static; `IS NULL`, `IS [NOT] DISTINCT FROM`, `COALESCE`, `OR` and `CASE` are left alone). On one side of a `FULL JOIN` it works as a `LEFT JOIN` from that side |
| GA005 | not-in-null | fail | `x NOT IN (SELECT y ...)` (or `NOT (x IN (SELECT y ...))`) where the subquery returns a NULL: the condition is never true |
| GA006 | grain-violated | fail / warn | with `grain`: values that appear on more than one answer row (fail), rows with a NULL grain value (warn) |
| GA007 | total-mismatch | fail | with `total_column`: `SUM(total_column)` of the answer against `expect_total` or the one number `against` returns, within `tolerance` |
| GA008 | join-not-verifiable | warn | a join that cannot be measured: no equality between columns, a cross join, a join to two earlier tables at once, a function source |

Aggregates a repeated row cannot change are not flagged: `MIN`, `MAX`, `COUNT(DISTINCT ...)`, `ANY_VALUE`,
`BOOL_AND`/`BOOL_OR`. An aggregate that reads columns of both sides of a join (`SUM(i.qty * p.price)`) has that
join as its own grain, so that join is not a fan-out for it.

## How a join is measured

The query is parsed and qualified (`USING` becomes `ON`, unqualified columns get their table from the
connection's metadata). For every `SELECT` that joins tables and aggregates (the main query, each CTE and each
subquery), the joins form a tree. For each aggregate and each join, the side of the join the aggregate's table
is on is the near side; the other side is the far side. One gated statement then counts, on the near table's
own rows (with the query's filters on that table):

- how many rows match more than one far row under the **full** join condition, including extra conditions
  such as `i.day >= p.valid_from AND i.day < p.valid_to` (so a validity-range join is measured correctly), and
  the far table's own filters;
- the largest number of matches for one row and the number of extra rows the join adds;
- for joins that do not keep unmatched rows: how many near rows have no partner in the far table (without the
  far table's own filters, so `JOIN customers c ON ... AND c.region = 'EU'` is not counted as a loss) and how
  many have a NULL join value.

`GROUP BY` expressions of the far side count: `GROUP BY i.item_id` with `SUM(o.amount)` over orders joined to
order items meets one item per group, so it is not reported. A `GROUP BY` column of a table further along (joined
through the far table) is joined into the count the same way. A comma join (`FROM a, b WHERE b.x = a.x`) or
`CROSS JOIN` with a `WHERE` equality is measured as a join on that equality. Conditions that span other tables
(a three-way `WHERE`) are not applied; the result notes say so. The measurement is therefore about the rows each
table can contribute, which is where fan-out comes from.

## What it costs, and what it never does

- Every statement is written by Gulliver and runs through the same gate as the other checks: estimate, budget,
  approval above the limit, loop guard and ledger. A statement over budget is not run; it is listed in
  `not_checked` with its `status` and, if a human can approve it, its `receipt_id`. The result has `queries_run`,
  `cost_usd` and a `receipt_id`.
- `max_checks` (0-20, default 8) caps the join and NULL statements together; the rest are listed in
  `not_checked`. A join it cannot measure uses no slot. `max_checks: 0` runs only the grain and total checks you
  asked for.
- `grain`, `total_column` and `against` are checked (names, policy, shape) before any statement runs, so a typo
  costs nothing. A query of more than 64 joins or 200 `SELECT`s is refused before it is analysed.
- The join checks return counts only, no row values. `total_column` returns a sum, and is refused
  (`status: block`) when the connection policy masks, hashes or denies the column or a column it is computed
  from (`salary + 0` counts as `salary`); `against` is held to the same rule. A query that returns the same
  column name twice gets no total: give each output its own alias. `against` is classified and gated like any
  query and must return one row with one number. Engine errors pass through the same scrubbing as
  `gulliver_run`, so a failing cast does not quote a masked or denied value.
- An empty answer adds up to 0 (SQL's `SUM` over no rows is NULL).
- It reads. Writes, several statements and the SQL the read-only gate refuses (GS001-GS004) are refused here too.

## Output

`status` (`ok`, `warn`, `fail`, `block`, `error`), `verdict` (one line), `evidence` (sentences to show with the
answer), `findings` (rule, severity, scope, message, fix, `measured` numbers), `checks` (each measuring
statement with its SQL and result), `not_checked`, `notes`, `answer_rows` and `total` when asked, `queries_run`,
`cost_usd`, `receipt_id`, `next_step`. `evidence`, `findings`, `checks`, `not_checked` and `notes` keep at most 50
entries each and a check's SQL at most 4,000 characters (it holds only the CTEs it reads); `truncated` counts what
was left out. The receipt also holds the SQL that was verified.

## What it does not cover

- It checks the SQL against the data, not against the question. A query that answers a different question
  correctly (the wrong date range, the wrong status filter) passes. `grain` and `against` are how the agent
  states the question's intent so it can be checked.
- Window functions, `HAVING`, `ORDER BY ... LIMIT` and nested aggregates are not analysed for fan-out.
  Correlated subqueries are skipped and listed. `GROUP BY ALL` is not expanded.
- Only an aggregate in the same `SELECT` as a join is measured. A CTE or derived table that joins without
  aggregating, read by a `SUM`, `AVG` or `COUNT` outside it, is listed in `not_checked` (status `warn`), not
  measured: aggregate inside it, or verify it on its own with `grain`.
- Tested end to end on DuckDB. On Postgres, BigQuery and Snowflake every kind of statement it writes (join,
  NULL, grain and total) is generated and checked to parse in that dialect, but not run against a live server in
  this repository.

Compared with a semantic layer (dbt Semantic Layer, Snowflake Cortex Analyst semantic models, Cube), which
prevents fan-out for the metrics someone defined, `verify-answer` needs no model up front and works on any SQL
an agent writes, on the tables as they are. The two work together: a semantic layer for the known metrics,
`verify-answer` for everything else.
