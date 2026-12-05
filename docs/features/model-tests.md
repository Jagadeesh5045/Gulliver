# Unit-test a model on fixture rows: `gulliver test`

A model is a SELECT. `gulliver test` runs it on rows you give, in a private in-memory DuckDB, and compares the
result with the rows you expect. No warehouse, no connection, no cost; the same sandbox as `fix --verify`
(no file, network or extension access).

## Commands

```bash
gulliver test models/daily.sql --given events.csv --expect expected.csv
gulliver test models/daily.sql --given raw.events=fixtures/ev.csv --given users.csv --expect out.csv --key user_id
gulliver test models/daily.sql --generate fixtures/ --seed 1     # write starting fixtures
gulliver test models/daily.sql --given events.csv --expect expected.csv --dialect bigquery --json
```

MCP: `gulliver_test(sql, given={table: csv_text}, given_rows={table: [{...}]}, expect=csv_text,
expect_rows=[{...}], key=[...], dialect=null, generate=false, seed=0)`. Over MCP fixtures are passed as text or
rows; the tool reads and writes no files (`generate=true` returns the CSV text).

Exit code: 0 when the rows match, 4 (`status: fail`) when they differ, 1 for a fixture that cannot be used.

## Fixtures

- One CSV per table the model reads, with a header row. The table is the file name (`events.csv` → `events`),
  or `TABLE=FILE` for a qualified name or one that needs quoting (`"my table"=rows.csv`). dbt `ref()` /
  `source()` are resolved like in lint.
- Only `.csv` files are read. A fixture that is a link to a credentials file (`gulliver.toml`, `*.env`, a key
  file) is refused.
- Types are read from how the values are spelled: `12` is an integer, `12.5` a decimal number, `2026-01-31` a
  date, `2026-01-31 10:00:00` a timestamp, `true` / `false` a boolean, anything else text. An empty cell is
  NULL. To set a type yourself, write it in the header: `amount:DECIMAL(10,2)` (quote the header cell when the
  type contains a comma).
- A column with only NULLs has no spelling to read; Gulliver tries the types the model accepts.
- Limits: 5 MB and 10,000 rows per fixture, `.csv` only.

## Result

```text
$ gulliver test models/daily.sql --given events.csv --expect expected.csv --key user_id
FAIL: 2 actual row(s), 2 expected
  - changed [user_id=3]: revenue: expected 8.0, got 7.0
```

Row order does not count and duplicate rows do (a multiset comparison). Without `--key` a difference is listed
as a missing row and an unexpected row; with `--key` rows are paired and only the cells that differ are shown.
Numbers are compared by value (`8` equals `8.0`). The lists are capped; the JSON has the counts.

## `--generate`

Writes one CSV per table with edge-case rows from the `--verify` generator (NULLs, empty strings, boundary
dates, duplicates, zero and negative numbers) and `expected.csv` with what the model returns on them today. That
is a regression fixture, not proof the model is right: read it before you commit it. The same seed gives the
same files. Files of the same name in the folder are replaced.

## Limits

- The model runs in DuckDB after translation from `--dialect`; a function DuckDB does not have fails the test
  with the engine's message.
- Column types come from the fixtures, not from your warehouse.
- One model per call; it does not build upstream models (give their rows as fixtures).
- The rows a result shows (`actual`, `missing_rows`, `unexpected_rows`, `changed_rows`) pass the result guard
  with the policy of the default connection (`--connection` picks another), custom `[policy.patterns]` included:
  fixtures are often copied from real tables. The comparison itself uses the real values; a masked cell that
  differs is still listed as changed. The result is marked `untrusted`.
- Over MCP a cancelled call stops the model.
