# Lineage export: OpenLineage and Mermaid

`gulliver lineage` prints the model graph for people. `--format` hands the same graph to other tools.

```bash
gulliver lineage --models models --format mermaid > lineage.mmd
gulliver lineage --models models --format openlineage --namespace warehouse.prod > lineage.ndjson
gulliver lineage --manifest target/manifest.json --format openlineage --json    # one JSON result
```

MCP: `gulliver_impact(models_dir=..., format="mermaid" | "openlineage", namespace=null)` without a target (the
namespace is `gulliver` unless you pass one). Without `--format` the output is unchanged.

## Mermaid

```text
graph LR
  n6f31304cdf["daily"]
  n28720365c5["top"]
  n6f31304cdf --> n28720365c5
  n862417b9e7[("events")]
  n862417b9e7 --> n6f31304cdf
```

Models are boxes, sources are cylinders. Node ids are a hash of the name and labels are reduced to letters,
digits, `_ . -` and spaces, so a table name cannot break the diagram. Paste it in a README or a PR comment
(GitHub renders `mermaid` code blocks). Capped at 300 nodes and 400 edges; a cut graph says so in a `%%` comment
and in `truncated`.

## OpenLineage

One [OpenLineage](https://openlineage.io) `JobEvent` per model, upstream models first, one JSON object per line
(with `--json`: a result object with an `events` list). A JobEvent is design-time lineage: it describes the job
and claims no run. Each event has:

- `job`: the model, with a `jobType` facet and the model's SQL in a `sql` facet (cut at 20,000 characters);
- `inputs`: the tables and models it reads;
- `outputs`: the model, with a `schema` facet and a `columnLineage` facet (which source columns feed each
  output column).

`--namespace` (default `gulliver`) is the namespace of every job and dataset: letters, digits and `_ . : / -`,
at most 200 characters. Capped at 500 models (`truncated`); models that could not be parsed are listed under
`skipped`. Post each line to an OpenLineage backend such as Marquez (`POST /api/v1/lineage`).

## Limits

- Dataset names are the names in your SQL; they are not mapped to a warehouse URI.
- Column lineage is what the lineage engine knows: a `select *` over a source without a known schema has none.
