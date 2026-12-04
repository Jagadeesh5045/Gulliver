# Your own recognizers: `[policy.patterns]` and `deny_columns`

The [result guard](guard.md) knows e-mail addresses, IBANs, card numbers and API keys. It cannot know your
employee numbers or your internal token format. Two settings in `gulliver.toml` add them.

```toml
[policy]                                   # for every connection
deny_columns = ["salary", "hr.people.national_id"]

[policy.patterns.employee_id]
regex = "EMP-[0-9]{6}"
kind = "pii"                               # pii (default) or secret
action = "mask"                            # optional: allow, warn, mask, hash, last4, deny

[policy.patterns.ticket_key]
regex = "tk_live_[0-9a-f]{16}"
kind = "secret"

[connections.crm.policy.patterns.member_no]    # for one connection (wins over [policy] on the same name)
regex = "M[0-9]{8}"
```

## Patterns

- A pattern tags a column when its cells match the pattern as a whole (at least 60% of the non-empty text
  cells, like the built-in shapes). The category is `pii:<name>` or `secret:<name>`; a masked cell reads
  `[masked:pii:employee_id]`.
- Without `action` the column follows the connection's `pii` or `secrets` action (default: warn and mask).
- A `secret` pattern is also searched for inside longer text cells and masked there with the `secrets` action,
  like the built-in API-key shapes.
- `gulliver inspect --sensitive --scan N` uses the patterns too.
- Python `re` syntax, at most 300 characters and 50 patterns. Names are lowercase letters, digits and `_`.

## Slow patterns are refused

A regular expression from a config file runs on every previewed cell, so a slow one stalls every query. At
config load each pattern is compiled and run against growing inputs built from its own characters. A pattern
is refused, with a `ConfigError` that names it, when it:

- does not compile, or is longer than 300 characters;
- matches empty text (it would tag every cell);
- takes more than 50 ms on one probe input (catastrophic backtracking, for example `(a+)+$` or `(x|x)*y`).

The probe is a test, not a proof: it catches the usual nested repeats, not every possible slow pattern. Write
bounded repeats (`[0-9]{1,20}`, not `[0-9]+`) and anchor on a literal prefix.

## Column deny list

`deny_columns` lists columns that are never returned: a bare column name (any table), `table.column` or
`schema.table.column`, compared without case. It is the same as `columns = { name = "deny" }` under a
connection's policy, as one list for all connections, and it wins over a looser `columns` entry. A query that
selects a denied column (also through `*` or an expression) is blocked at preflight; `count(salary)` and a
filter on it still work. Exact names only, no wildcards.

## Limits

- Patterns look at values in previews. They do not rename or classify columns by name; use `deny_columns` or
  `[connections.<name>.policy.columns]` for that.
- The top-level `[policy]` takes only `patterns` and `deny_columns`. `pii`, `secrets`, `injection`, `categories`
  and `columns` stay per connection.
