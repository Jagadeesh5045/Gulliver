# Anomaly checks: `gulliver check --anomaly`

`--min-rows 1000` and `--max-null email=5` are limits you choose. An anomaly check has no limit to choose: it
compares this run with the check's own earlier runs and fails when a value is far outside what is normal for
this table.

```bash
gulliver check events --fresh ts=24h --max-null email=5 --anomaly
gulliver check events --anomaly            # row count only
```

```toml
[checks.events]
target = "events"
fresh = { ts = "24h" }
max_null = { email = 5 }
anomaly = true                 # judge volume, NULL rate and freshness against the history
# anomaly_sensitivity = 3.5    # width of the band; lower is stricter (0.5 to 100)
# anomaly_min_runs = 5         # earlier runs needed before a value is judged (3 or more)
# anomaly_history = 30         # how many runs are kept and used (up to 500)
```

MCP: `gulliver_check(..., anomaly=true)`.

## What is compared

| Check | Value | Fails when |
| --- | --- | --- |
| `anomaly_volume` | row count | above or below the band |
| `anomaly_null_rate` | percent NULL of each `not_null` / `max_null` column | above the band |
| `anomaly_freshness` | age in hours of each `fresh` column | above the band (staler than usual) |

The band is `median ± sensitivity × 1.4826 × MAD` over the last runs, where MAD is the median absolute
deviation. Median and MAD are robust: one bad day in the history does not move the band. A history that never
varied would have a band of width zero, so each band has a minimum width (1% of the row count, 0.5 percentage
point of NULL rate, 10% of the usual age). A failed anomaly check gives `status: fail` (exit 4) like any other
check, with `value`, `median`, `low`, `high` and `runs` in the outcome.

With fewer than `anomaly_min_runs` earlier runs the outcome says `learning: true` and passes.

## History

Every `gulliver check` run (with or without `--anomaly`) appends its measurements to
`.gulliver/checks/<key>.history.json`, next to the existing row-count file: the last 30 runs (or
`anomaly_history`) per connection, target and `--where`. Nothing is written to the warehouse, and the anomaly
check adds no query: it uses the numbers the one check scan already returned.

The result is a pure function of that file and this run: no randomness and no model. A flagged run is recorded
too, so a real change of level becomes the new normal after about half the history; delete the file to start
over.

## Limits

- No seasonality: a table that is 5 times bigger on Mondays needs its own check (`--where`) or a wider band.
- The history is local to the `.gulliver` folder. In CI, cache that folder between runs or nothing is learned.
- Run the check on a schedule; runs at irregular times make freshness ages vary more.
