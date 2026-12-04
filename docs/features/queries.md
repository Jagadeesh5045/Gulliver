# `gulliver query`: named queries with typed parameters

**The problem.** Some questions come back every week and a human already knows the right SQL for them. Letting
the agent rewrite that SQL each time is slower and riskier than letting it call the query by name. A human
defines the query once in `gulliver.toml`; the agent lists the queries, picks one and gives parameters.

```toml
[queries.orders_by_country]
description = "Orders per day for one country"
sql = "SELECT day, COUNT(*) AS orders FROM orders WHERE country = :country AND day >= :since GROUP BY day"

[queries.orders_by_country.params.country]
type = "string"
choices = ["NL", "BE", "DE"]
example = "NL"

[queries.orders_by_country.params.since]
type = "date"
default = "2026-01-01"
```

```bash
gulliver query                                           # list: description, parameters, estimate
gulliver query orders_by_country -p country=NL -p since=2026-02-01 --json
gulliver query orders_by_country --params-json '{"country": "NL"}'
```

MCP: one tool, `gulliver_query`. Without `name` it lists the queries (paged with `limit` and `offset`); with
`name` and `params` it runs one. Other arguments: `connection`, `max_rows`.

## Definition

| Key | Meaning |
|---|---|
| `sql` | One statement with `:name` placeholders. Required. |
| `description` | Shown in the list. |
| `connection` | Run on this connection (default: the default connection). |
| `max_rows` | Preview rows, unless the caller passes its own. |
| `params.<name>` | A table, or just the type name: `params = { customer = "integer" }`. |

Parameter keys: `type` (`string`, `integer`, `number`, `boolean`, `date`, `timestamp`; default `string`),
`default` (makes it optional), `example` (used only for the estimate in the list), `description`, `choices`,
`min` / `max` (numbers), `max_length` (strings, default 500). A placeholder that is not declared, or a declared
parameter the SQL does not use, is an error that tells the human to fix `gulliver.toml`.

## Parameters are bound, never pasted

The SQL is parsed, each `:name` node is replaced by a typed literal node, and the statement is generated again
by the SQL parser, which escapes strings for the dialect. The bound statement is then parsed once more and must
have the same shape as the template, or the call is refused. So `country = "NL' OR '1'='1"` is compared as a
string and matches no row. A value of the wrong type, an unknown parameter and a missing required one return
`status: error` before anything runs.

## Still gated

A named query is not a way around the budget. Running one goes through `gulliver run`: read-only gate, lint,
estimate, budget, rehearsal and approval rules, runaway guard, result guard, receipt. The receipt names the
query and its parameters. Writes are never allowed through `gulliver query`.

The list shows an estimate per query, computed when you list them with each parameter's `default` or
`example`. No data is read for it. A query with a required parameter that has neither says
`estimate.status: unknown`.

## Limits

- Parameters are single values: no lists (`IN (:ids)`) and no identifiers (table or column names).
- `:name` inside a string literal or comment is not a placeholder.
- The estimate in the list is for the default or example values; other values can cost more.
