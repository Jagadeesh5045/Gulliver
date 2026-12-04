"""dbt exposures: the dashboards, notebooks, ML models and applications that read your models.

A dbt manifest lists them under `exposures`, each with an owner and the models or sources it depends on.
`gulliver impact --manifest` and `gulliver review` use this to say which of them a change reaches, and who to
tell. Reach is per model: an exposure does not say which columns it reads, so every exposure on a changed or
affected model is named.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MAX_EXPOSURES = 50   # per result
_MAX_TEXT = 200


def read_manifest(path: str) -> dict[str, Any]:
    """The manifest as a dict ({} when it is not a JSON object). The caller has already validated the path."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return text[:_MAX_TEXT] if text else None


def _node_name(unique_id: str) -> tuple[str, str]:
    """'model.proj.orders' -> ('model', 'orders'); 'source.proj.raw.events' -> ('source', 'raw.events')."""
    parts = unique_id.split(".")
    kind = parts[0]
    if kind == "source" and len(parts) >= 4:
        return kind, ".".join(parts[2:4]).lower()
    return kind, parts[-1].lower()


def parse(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Every exposure with its owner and what it reads. Malformed entries are skipped, not guessed."""
    raw = manifest.get("exposures")
    out: list[dict[str, Any]] = []
    if not isinstance(raw, dict):
        return out
    for unique_id in sorted(raw):
        item = raw[unique_id]
        if not isinstance(item, dict) or not _text(item.get("name")):
            continue
        depends = item.get("depends_on")
        nodes = depends.get("nodes") if isinstance(depends, dict) else None
        models: set[str] = set()
        sources: set[str] = set()
        for node in nodes if isinstance(nodes, list) else []:
            if not isinstance(node, str):
                continue
            kind, name = _node_name(node)
            if kind == "source":
                sources.add(name)
            elif kind in ("model", "seed", "snapshot"):
                models.add(name)
        entry: dict[str, Any] = {"name": _text(item.get("name")), "type": _text(item.get("type")) or "exposure"}
        owner = item.get("owner")
        if isinstance(owner, dict):
            who = {k: _text(owner.get(k)) for k in ("name", "email") if _text(owner.get(k))}
            if who:
                entry["owner"] = who
        for key in ("label", "url", "maturity"):
            if _text(item.get(key)):
                entry[key] = _text(item.get(key))
        entry["_models"], entry["_sources"] = models, sources
        out.append(entry)
    return out


def _matches(a: str, b: str) -> bool:
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def reached(exposures: list[dict[str, Any]], models: list[str], tables: list[str] | None = None,
            limit: int = MAX_EXPOSURES) -> dict[str, Any]:
    """The exposures that read one of `models` (by model name) or `tables` (a source or model, by table name).

    Returns {"exposures": [...], "count": n, "truncated": bool}; each exposure lists `via`, the models or
    sources that connect it to the change."""
    wanted = {m.lower() for m in models}
    targets = [t.lower() for t in tables or []]
    hits: list[dict[str, Any]] = []
    for exposure in exposures:
        via = {m for m in exposure["_models"] if m in wanted}
        via |= {m for m in exposure["_models"] if any(_matches(m, t) for t in targets)}
        via |= {s for s in exposure["_sources"] if any(_matches(s, t) for t in targets)}
        if via:
            hits.append({**{k: v for k, v in exposure.items() if not k.startswith("_")}, "via": sorted(via)})
    return {"exposures": hits[:limit], "count": len(hits), "truncated": len(hits) > limit}


def describe(exposure: dict[str, Any]) -> str:
    """'weekly_kpis (dashboard, owner Data Team <data@example.com>)' for text and markdown output."""
    owner = exposure.get("owner") or {}
    who = " ".join(x for x in (owner.get("name"), f"<{owner['email']}>" if owner.get("email") else None) if x)
    return f"{exposure['name']} ({exposure['type']}" + (f", owner {who}" if who else ", no owner") + ")"
