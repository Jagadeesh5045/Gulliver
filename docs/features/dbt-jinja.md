# dbt Jinja without dbt, and `--compiled`

**The problem.** dbt models are SQL with Jinja in it. Gulliver lints and traces them without dbt installed, but
it used to only strip the Jinja: a `{% for %}` loop, a project macro or a `var()` left SQL that did not parse
(lint finding GV900), and a file of `{% macro %}` definitions was reported as broken SQL.

Gulliver now renders the common Jinja itself, with a small sandboxed renderer:

| Supported | |
|---|---|
| dbt names | `ref()`, `source()`, `var()` (from `vars:` in `dbt_project.yml`, else the default), `config()` (renders nothing), `this`, `target.name` / `target.schema`, `is_incremental()` (true, so the incremental filter is linted), `env_var()` (the default only) |
| Statements | `{% set %}` (inline and block), `{% if %}` / `{% elif %}` / `{% else %}`, `{% for %}` with `loop`, `{% macro %}`, `{% raw %}`, comments, whitespace control (`{%-`, `-%}`) |
| Expressions | literals, lists, dicts, `a.b`, `a[b]`, `~ + - * / %`, comparisons, `in`, `and` / `or` / `not`, `x if c else y`, `is defined` / `none` / `string` / `number` |
| Filters | `default`, `lower`, `upper`, `trim`, `title`, `capitalize`, `string`, `int`, `float`, `abs`, `round`, `length`, `list`, `first`, `last`, `join`, `replace`, `sort`, `reverse`, `unique` |
| Project macros | every `{% macro %}` in the project's macro folders (`macro-paths`, default `macros/`), found by walking up from the model to `dbt_project.yml` |

It applies to `gulliver lint` on files, `gulliver fix` on files, `lineage`, `impact` and `drift`. `gulliver review`
reads file versions from git, so it renders them with the same renderer but without the project's macro folder
(a project macro renders as `NULL` there).
Lint positions still point into your source file. Text produced by a loop or a macro call maps back to the tag
that produced it, and autofixes are not placed inside such a region.

A file that holds only `{% macro %}`, `{% test %}`, `{% materialization %}` or `{% docs %}` blocks is not a model:
lint skips it instead of reporting GV900, and lineage does not list it.

## It is a sandbox

The renderer is written for this purpose and is not Jinja2. It never evaluates Python from a model file: there
are no imports or includes, attribute access works on dicts only, method calls go through a fixed table, and
`env_var()` never reads the environment. Loops, recursion, range sizes and output size are capped. Nothing
reads the network or files outside the project folder.

## What it does not render

- Package macros (`dbt_utils.star(...)`), `adapter.*`, `run_query`, and any name Gulliver does not know render
  as `NULL` inside `{{ }}`. That is the same placeholder as before; the SQL parses, but that expression is not
  the real one.
- `{% call %}`, `{% do %}`, `{% import %}`, `{% include %}` and custom tags are outside the subset. For a file
  that uses them Gulliver falls back to the old behaviour (strip the Jinja).
- Only scalar `vars:` (top level and one level under the project name) are read from `dbt_project.yml`.
- `target` has fixed placeholder values (`name` dev, `schema` main, empty `type`), so adapter-specific branches
  take the `else` side.

## `--compiled`: use dbt's own output

When dbt has compiled the project, its output is exact. Point Gulliver at it:

```bash
dbt compile
gulliver lint models/ --compiled target/compiled
gulliver lineage --models models/ --compiled target/compiled
gulliver impact raw.orders.amount --models models/ --compiled target/compiled
```

MCP: `gulliver_impact` takes `compiled`. For each model file Gulliver looks for the file with the same relative
path under the compiled folder (`target/compiled/<project>/models/...`) and reads the SQL from it; a model
without a compiled file is rendered as described above. The lint result says how many files used compiled SQL
(`compiled.files`). Positions are matched line by line to your source where the lines are the same and fall back
to the top of the file otherwise, and no autofix is offered for a compiled file. `--compiled` is not yet a flag
of `gulliver review` or `gulliver drift`; `review` can read a dbt manifest instead. A compiled file that is a
link to a credentials file (`gulliver.toml`, `*.env`, a key file) is not read; the model is rendered instead.
