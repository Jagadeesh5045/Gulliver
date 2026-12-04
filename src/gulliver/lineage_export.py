"""Lineage in formats other tools read: OpenLineage events and a Mermaid graph.

  openlineage   one OpenLineage JobEvent per model (static, design-time lineage: no run is claimed), with the
                model's upstream datasets as inputs and a columnLineage facet on its output. Send each event to
                any OpenLineage backend (Marquez, DataHub, Atlan, ...) as it is.
  mermaid       a `graph LR` of sources and models, for a README, a PR comment or dbt-docs-style pages.

Both are built from the same graph as `gulliver lineage` / `gulliver_impact` and are size-capped: a result
that was cut says so (`truncated`), it never silently drops models.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .lineage import Model

FORMATS = ("openlineage", "mermaid")
PRODUCER = f"https://github.com/laaielichter/Gulliver/tree/v{__version__}"
SCHEMA_URL = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/JobEvent"
_FACETS = "https://openlineage.io/spec/facets/"
COLUMN_LINEAGE_URL = _FACETS + "1-2-0/ColumnLineageDatasetFacet.json#/$defs/ColumnLineageDatasetFacet"
SCHEMA_FACET_URL = _FACETS + "1-2-0/SchemaDatasetFacet.json#/$defs/SchemaDatasetFacet"
SQL_FACET_URL = _FACETS + "1-1-0/SQLJobFacet.json#/$defs/SQLJobFacet"
JOB_TYPE_URL = _FACETS + "2-0-4/JobTypeJobFacet.json#/$defs/JobTypeJobFacet"
DEFAULT_NAMESPACE = "gulliver"
MAX_EVENTS = 500            # models per OpenLineage export
MAX_SQL_CHARS = 20_000      # the sql facet of one event
MAX_MERMAID_EDGES = 400
MAX_MERMAID_NODES = 300
MAX_LABEL = 80
_NAMESPACE_RE = re.compile(r"[A-Za-z0-9_.:/\-]{1,200}")


def check_namespace(namespace: str | None) -> str:
    """A namespace is copied into every event, so keep it to plain URL-like text."""
    text = DEFAULT_NAMESPACE if namespace is None else str(namespace).strip()
    if not _NAMESPACE_RE.fullmatch(text):
        raise ValueError("namespace must be 1-200 characters of letters, digits and _ . : / -")
    return text


def _facet(url: str, **body: Any) -> dict[str, Any]:
    return {"_producer": PRODUCER, "_schemaURL": url, **body}


def _event(model: Model, namespace: str, event_time: str, include_sql: bool) -> dict[str, Any]:
    inputs = [{"namespace": namespace, "name": name} for name in sorted(model.tables) if name != model.name]
    output: dict[str, Any] = {"namespace": namespace, "name": model.name}
    columns = sorted(c for c in model.columns if c != "*")
    facets: dict[str, Any] = {}
    if columns:
        facets["schema"] = _facet(SCHEMA_FACET_URL, fields=[{"name": c} for c in columns])
        fields = {c: {"inputFields": [{"namespace": namespace, "name": table, "field": column}
                                      for table, column in sorted(model.columns[c])]} for c in columns}
        fields = {c: v for c, v in fields.items() if v["inputFields"]}
        if fields:
            facets["columnLineage"] = _facet(COLUMN_LINEAGE_URL, fields=fields)
    if facets:
        output["facets"] = facets
    job_facets: dict[str, Any] = {"jobType": _facet(JOB_TYPE_URL, processingType="BATCH", integration="GULLIVER",
                                                    jobType="MODEL")}
    if include_sql and model.sql:
        job_facets["sql"] = _facet(SQL_FACET_URL, query=model.sql[:MAX_SQL_CHARS])
    return {"eventTime": event_time, "producer": PRODUCER, "schemaURL": SCHEMA_URL,
            "job": {"namespace": namespace, "name": model.name, "facets": job_facets},
            "inputs": inputs, "outputs": [output]}


def openlineage(models: dict[str, Model], order: list[str] | None = None, namespace: str | None = None,
                event_time: str | None = None, include_sql: bool = True,
                max_events: int = MAX_EVENTS) -> dict[str, Any]:
    """OpenLineage JobEvents, upstream models first. `event_time` (ISO 8601) defaults to now, in UTC."""
    namespace = check_namespace(namespace)
    when = event_time or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    names = [n for n in (order or sorted(models)) if n in models and not models[n].error]
    skipped = sorted(n for n in models if models[n].error)
    events = [_event(models[n], namespace, when, include_sql) for n in names[:max_events]]
    out: dict[str, Any] = {"format": "openlineage", "namespace": namespace, "events": events,
                           "models": len(names), "truncated": len(names) > max_events}
    if skipped:
        out["skipped"] = skipped
    return out


def _label(text: str) -> str:
    """Text that is safe inside a quoted Mermaid node label."""
    text = text if len(text) <= MAX_LABEL else text[:MAX_LABEL - 3] + "..."
    return re.sub(r"[^A-Za-z0-9_.\- ]", "_", text)


def mermaid(models: dict[str, Model], max_edges: int = MAX_MERMAID_EDGES,
            max_nodes: int = MAX_MERMAID_NODES) -> dict[str, Any]:
    """A Mermaid `graph LR`: sources as cylinders, models as boxes, an arrow from each upstream to its reader."""
    edges = sorted({(up, m.name) for m in models.values() for up in m.tables if up != m.name})
    ids: dict[str, str] = {}
    lines = ["graph LR"]
    shown = 0
    truncated = False

    def node(name: str) -> str | None:
        nonlocal truncated
        if name not in ids:
            if len(ids) >= max_nodes:
                truncated = True
                return None
            ids[name] = "n" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]
            shape = f'["{_label(name)}"]' if name in models else f'[("{_label(name)}")]'
            lines.append(f"  {ids[name]}{shape}")
        return ids[name]

    for name in sorted(models):  # a model nothing reads and that reads nothing still belongs in the picture
        node(name)
    for up, down in edges:
        if shown >= max_edges:
            truncated = True
            break
        a, b = node(up), node(down)
        if a is None or b is None:
            continue
        lines.append(f"  {a} --> {b}")
        shown += 1
    if truncated:
        lines.append(f"  %% cut to {max_nodes} nodes and {max_edges} edges; the JSON lineage has everything")
    return {"format": "mermaid", "mermaid": "\n".join(lines) + "\n", "nodes": len(ids), "edges": shown,
            "total_edges": len(edges), "truncated": truncated}
