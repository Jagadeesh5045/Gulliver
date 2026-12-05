"""What `gulliver review` reads from the dbt manifest of the branch, next to the SQL itself:

  project rules   GP001+ (dbt_rules.py): tests and documentation of the models the change touches
  exposures       the dashboards and other dbt exposures the change reaches, with their owners

The manifest is `--manifest-head` in manifest mode, or `--manifest` next to `--models` in git mode. Without a
manifest neither is reported (a note says so only when it was asked for).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import dbt_rules, exposures, lineage

MAX_LISTED = 10


def apply(collected: dict[str, Any], entries: list[dict[str, Any]], head_models: dict[str, lineage.Model],
          policy: Any, flag: Callable[[str, str, str], None], notes: list[str]) -> None:
    """Add `project_rules` and `exposures` to the entry of each changed model, and the flags they raise."""
    path = collected.get("project_manifest")
    if not path:
        return
    try:
        manifest = exposures.read_manifest(path)
    except (OSError, ValueError):
        notes.append(f"The dbt manifest {path} could not be read; project rules and exposures were skipped.")
        return
    project = dbt_rules.Project(manifest) if getattr(policy, "project_rules", True) else None
    known = exposures.parse(manifest)
    for entry in entries:
        name = entry["model"]
        if project is not None and entry["change"] != "removed":
            model = head_models.get(name)
            columns = set(model.columns) if model is not None and not model.error and model.columns else None
            found = project.check(name, columns)
            if found:
                entry["project_rules"] = found
            for f in found:
                if f["severity"] in ("error", "warn"):
                    flag("project_rule", name, f"{f['message']} ({f['rule']} {f['name']})")
        if known and entry.get("classification") != "cosmetic":
            below = [a["model"] for a in lineage.impact(head_models, [(name, "*")])["affected"]]
            hit = exposures.reached(known, [name, *below])
            if hit["count"]:
                entry["exposures"] = hit["exposures"]
                if hit["truncated"]:
                    entry["exposures_total"] = hit["count"]
                if entry.get("classification") == "breaking":
                    names = ", ".join(exposures.describe(x) for x in hit["exposures"][:3])
                    more = f" (+{hit['count'] - 3} more)" if hit["count"] > 3 else ""
                    flag("exposure", name, f"{name}: this breaking change reaches {hit['count']} exposure(s): "
                                           f"{names}{more}")


def finish(result: dict[str, Any]) -> dict[str, Any]:
    """Roll the per-model findings up: `exposures` for the whole change and two counts in the summary."""
    entries = result.get("models") or []
    merged: dict[str, dict[str, Any]] = {}
    for entry in entries:
        for exposure in entry.get("exposures") or []:
            item = merged.setdefault(exposure["name"], {**exposure, "via": [], "models": []})
            item["via"] = sorted(set(item["via"]) | set(exposure["via"]))
            item["models"].append(entry["model"])
    rule_count = sum(len(e.get("project_rules") or []) for e in entries)
    if merged:
        result["exposures"] = [merged[k] for k in sorted(merged)][:exposures.MAX_EXPOSURES]
        result["summary"]["exposures"] = len(merged)
    if rule_count:
        result["summary"]["project_rules"] = rule_count
    return result


def markdown(result: dict[str, Any]) -> list[str]:
    """The PR-comment block that names the dashboards and owners."""
    reached = result.get("exposures") or []
    if not reached:
        return []
    lines = ["**Dashboards and other exposures this change reaches**", ""]
    for x in reached[:MAX_LISTED]:
        url = f" - {x['url']}" if x.get("url") else ""
        lines.append(f"- `{x['name']}` ({x['type']}) - owner: {_owner(x)}{url} - through "
                     + ", ".join(f"`{m}`" for m in x["via"][:5]) + (" ..." if len(x["via"]) > 5 else ""))
    total = result["summary"].get("exposures", len(reached))
    if total > MAX_LISTED:
        lines.append(f"- ... and {total - MAX_LISTED} more (see the JSON report)")
    return [*lines, ""]


def _owner(exposure: dict[str, Any]) -> str:
    owner = exposure.get("owner") or {}
    text = " ".join(x for x in (owner.get("name"), f"<{owner['email']}>" if owner.get("email") else None) if x)
    return text.replace("|", "/").replace("`", "'") or "none listed"


def model_lines(entry: dict[str, Any]) -> list[str]:
    """Detail lines for one model in the PR comment."""
    lines = [f"- {f['severity']} {f['rule']} {f['name']}: {f['message']}. Fix: {f['fix']}"
             for f in entry.get("project_rules") or []]
    for x in (entry.get("exposures") or [])[:MAX_LISTED]:
        lines.append(f"- exposure `{x['name']}` ({x['type']}, owner: {_owner(x)}) <- {', '.join(x['via'][:5])}")
    return lines
