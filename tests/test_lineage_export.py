"""lineage --format openlineage|mermaid: valid, deterministic and size-capped."""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from gulliver import features, lineage, lineage_export
from gulliver.cli import main
from gulliver.mcp_server import build_server


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "models"
    root.mkdir()
    (root / "stg.sql").write_text("select event_id, user_id, amount from {{ source('raw', 'events') }}\n",
                                  encoding="utf-8")
    (root / "mart.sql").write_text("select user_id, sum(amount) as total from {{ ref('stg') }} group by 1\n",
                                   encoding="utf-8")
    return str(root)


def _check_facet(facet):
    assert facet["_producer"].startswith("https://") and facet["_schemaURL"].startswith("https://openlineage.io/spec/")


def test_openlineage_events_have_the_required_fields(folder):
    result = features.lineage_overview(folder, fmt="openlineage", namespace="warehouse")
    assert result["status"] == "ok" and result["truncated"] is False and result["models"] == 2
    assert [e["job"]["name"] for e in result["events"]] == ["stg", "mart"]  # upstream first
    for event in result["events"]:
        assert set(event) == {"eventTime", "producer", "schemaURL", "job", "inputs", "outputs"}
        assert event["schemaURL"].endswith("#/$defs/JobEvent")
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", event["eventTime"])
        assert event["job"]["namespace"] == "warehouse"
        for facet in event["job"]["facets"].values():
            _check_facet(facet)
        for dataset in [*event["inputs"], *event["outputs"]]:
            assert dataset["namespace"] == "warehouse" and dataset["name"]
            for facet in (dataset.get("facets") or {}).values():
                _check_facet(facet)
    mart = result["events"][1]
    assert mart["inputs"] == [{"namespace": "warehouse", "name": "stg"}]
    fields = mart["outputs"][0]["facets"]["columnLineage"]["fields"]
    assert fields["total"]["inputFields"] == [{"namespace": "warehouse", "name": "stg", "field": "amount"}]
    assert [f["name"] for f in mart["outputs"][0]["facets"]["schema"]["fields"]] == ["total", "user_id"]
    assert "sum(amount)" in mart["job"]["facets"]["sql"]["query"]
    json.dumps(result)


def test_openlineage_is_deterministic_and_capped():
    models = {f"m{i:03d}": lineage.Model(name=f"m{i:03d}", sql="select a from raw.t") for i in range(7)}
    graph = lineage.build(models)
    a = lineage_export.openlineage(models, graph["order"], event_time="2026-01-01T00:00:00Z", max_events=5)
    b = lineage_export.openlineage(models, graph["order"], event_time="2026-01-01T00:00:00Z", max_events=5)
    assert a == b and len(a["events"]) == 5 and a["truncated"] is True and a["models"] == 7


def test_openlineage_skips_models_that_do_not_parse_and_says_so():
    models = {"ok": lineage.Model(name="ok", sql="select a from raw.t"),
              "bad": lineage.Model(name="bad", sql="select from from")}
    graph = lineage.build(models)
    out = lineage_export.openlineage(models, graph["order"])
    assert [e["job"]["name"] for e in out["events"]] == ["ok"] and out["skipped"] == ["bad"]


def test_bad_namespace_is_an_error(folder):
    result = features.lineage_overview(folder, fmt="openlineage", namespace='x" onload="1')
    assert result["status"] == "error" and "namespace" in result["error"]


def test_mermaid_graph(folder):
    result = features.lineage_overview(folder, fmt="mermaid")
    text = result["mermaid"]
    assert text.startswith("graph LR\n") and result["edges"] == 2 and result["truncated"] is False
    assert '[("raw.events")]' in text and '["mart"]' in text
    ids = dict(re.findall(r'^  (n[0-9a-f]{10})\[\(?"([^"]+)"', text, re.M))
    by_name = {v: k for k, v in ids.items()}
    assert f"  {by_name['raw.events']} --> {by_name['stg']}" in text
    assert f"  {by_name['stg']} --> {by_name['mart']}" in text


def test_mermaid_labels_cannot_break_out_and_the_graph_is_capped():
    models = {'a"]; click x': lineage.Model(name='a"]; click x', sql="select 1 as x")}
    lineage.build(models)
    text = lineage_export.mermaid(models)["mermaid"]
    assert '"a___ click x"' in text and "];" not in text
    many = {f"m{i}": lineage.Model(name=f"m{i}", sql=f"select a from raw.t{i}") for i in range(30)}
    lineage.build(many)
    out = lineage_export.mermaid(many, max_edges=10, max_nodes=100)
    assert out["edges"] == 10 and out["total_edges"] == 30 and out["truncated"] is True
    assert "%% cut to" in out["mermaid"]


def test_default_lineage_result_is_unchanged(folder):
    result = features.lineage_overview(folder)
    assert set(result) == {"status", "models", "sources", "edges", "cycles", "errors", "next_step"}


def test_cli_formats(folder, state, capsys):
    assert main(["lineage", "--models", folder, "--format", "openlineage"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2 and all(json.loads(line)["job"]["name"] for line in lines)
    assert main(["lineage", "--models", folder, "--format", "mermaid"]) == 0
    assert capsys.readouterr().out.startswith("graph LR\n")
    assert main(["lineage", "--models", folder, "--format", "mermaid", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["format"] == "mermaid"
    with pytest.raises(SystemExit):
        main(["lineage", "--models", folder, "--format", "dot"])


def test_mcp_impact_format_argument(folder, state):
    async def call(fmt):
        result = await build_server().call_tool("gulliver_impact", {"models_dir": folder, "format": fmt})
        return json.loads(result[0].text) if isinstance(result, list) else result.structured_content

    assert asyncio.run(call("mermaid"))["mermaid"].startswith("graph LR")
    assert len(asyncio.run(call("openlineage"))["events"]) == 2
    assert "models" in asyncio.run(call("summary"))
