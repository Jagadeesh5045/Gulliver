# dbt project rules and exposures in `gulliver review`

Give `gulliver review` the dbt manifest of the branch and it also reads what the manifest says about the models
the pull request changes: their tests, their documentation, and the dashboards that depend on them. Only changed
models are checked, so an old project does not bury a small PR.

```bash
gulliver review --models models --base origin/main --manifest target/manifest.json
gulliver review --manifest-base prod/manifest.json --manifest-head target/manifest.json   # head is used
gulliver impact orders.amount --manifest target/manifest.json                              # exposures only
gulliver rules --family dbt
```

MCP: `gulliver_review(models, base, manifest=...)`, `gulliver_impact(target, manifest=...)`.

## Project rules

| Rule | Name | Default | What it finds |
| --- | --- | --- | --- |
| GP001 | model-without-tests | warn | a changed model with no data test and no unit test |
| GP002 | key-without-tests | warn | tests exist, but no column (or the declared key) has `unique` + `not_null`, a primary-key constraint or `unique_combination_of_columns` |
| GP003 | undocumented-model | info | no model `description` |
| GP004 | undocumented-columns | info | output columns without a `description` (the first 20 are listed) |

Each changed model gets a `project_rules` list in the JSON. GP001 and GP002 raise the review flag `project_rule`
(the review becomes `warn`); GP003 and GP004 are listed without a flag. To block a merge on them, add
`"project_rule"` to `[review] fail_on`. To turn the rules off: `[review] project_rules = false`.

The declared key is the model's `primary_key` constraint, else `config.unique_key`. Removed models are skipped.

## Exposures

dbt `exposures` name the dashboards, notebooks and applications that read your models, with an owner. For each
changed model the review lists the exposures on that model and on the models downstream of it, and raises the
flag `exposure`. The Markdown for the PR comment has a section with the exposure, its type, its owner and the
model that connects it to the change.

`gulliver impact --manifest` adds `exposures` to its result when the target (or a model it affects) feeds one,
sets `status: warn` and names the first three in `next_step`.

Reach is per model: an exposure does not say which columns it reads, so every exposure on an affected model is
named. At most 50 are listed (`exposures_total` has the count).

## Limits

- Needs a manifest (`dbt parse` or `dbt compile` writes one). Without it nothing is reported.
- Tests are read from the manifest only: generic tests, singular tests attached to a model, and unit tests.
