"""Offline SQL folder comparison: no CLI, driver, network or database required."""

import json
from dataclasses import replace

import pytest

from coop_data_doc.compare_adapter import CompareSide, comparison_seeds
from coop_data_doc.graph.model import LineageGraph, Node, NodeType


@pytest.fixture
def report():
    # Actual 0.1.23 compare ./a ./b --out result --destructive commented --json
    # Both had Widget; a adds qty and WidgetView, b alone defines Legacy.
    return json.loads("""
{
    "changes": [
        {
            "action": "drop",
            "destructive": true,
            "kind": "procedure",
            "name": "Legacy",
            "schema": "dbo"
        },
        {
            "action": "alter",
            "detail": "add column [qty] int NULL",
            "kind": "table",
            "name": "Widget",
            "schema": "dbo"
        },
        {
            "action": "add",
            "kind": "view",
            "name": "WidgetView",
            "schema": "dbo"
        }
    ],
    "choices": [
        "changed tables: ALTER where the target allows it, a manual rebuild note where it does not (default)",
        "destructive statements: commented out (--destructive commented)"
    ],
    "complete": true,
    "counts": {
        "add": 1,
        "alter": 1,
        "cosmetic": 0,
        "destructive": 1,
        "drop": 1,
        "total": 3,
        "unknown": 0
    },
    "detail": "report-detail.md",
    "notes": [],
    "ok": true,
    "path": "result",
    "script": {
        "batches": 6,
        "commented": 1,
        "destructive": 1,
        "manual": 0,
        "objects": 3,
        "statements": 2
    },
    "source": {
        "database": "a",
        "environment": "repo",
        "functions": 0,
        "kind": "sql source",
        "procedures": 0,
        "tables": 1,
        "triggers": 0,
        "views": 1
    },
    "state": "ok",
    "taken_at": "2027-01-01T01:11:31Z",
    "target": {
        "database": "b",
        "environment": "repo",
        "functions": 0,
        "kind": "sql source",
        "procedures": 1,
        "tables": 1,
        "triggers": 0,
        "views": 0
    }
}
""")


def node(kind, name, schema="dbo", **meta):
    return Node(
        id=Node.make_id(kind, schema, name),
        node_type=kind,
        name=name,
        schema_name=schema,
        source_file="objects.sql",
        metadata=meta,
    )


def side(database, *nodes):
    graph = LineageGraph(
        coverage={
            "observed": "scanned",
            "sources": {"sql": {"availability": "local", "files": 2, "declared": "partial"}},
        }
    )
    for item in nodes:
        graph.add_node(item)
    return CompareSide(graph, "sql", database, fresh=True, single_sql_repo=True)


@pytest.fixture
def sides():
    return {
        "source": side("a", node(NodeType.GOLD_TABLE, "widget"), node(NodeType.VIEW, "widgetview")),
        "target": side("b", node(NodeType.STORED_PROC, "legacy"), node(NodeType.SILVER_TABLE, "widget")),
    }


def test_scoped_direction_and_redaction(report, sides):
    report["notes"] = ["SELECT private"]
    report["changes"][0]["detail"] = "SELECT private"
    sides["source"].graph.nodes["view:dbo.widgetview"].metadata["detail"] = "SELECT private"
    expected = {
        "status": "observed",
        "matches": [
            {"index": 0, "action": "drop", "target": "stored_proc:dbo.legacy"},
            {
                "index": 1,
                "action": "alter",
                "source": "gold_table:dbo.widget",
                "target": "silver_table:dbo.widget",
            },
            {"index": 2, "action": "add", "source": "view:dbo.widgetview"},
        ],
        "unresolved": [],
        "evidence": {"source": "partial", "target": "partial"},
    }
    before = repr((report, sides))
    assert comparison_seeds(report, **sides) == expected
    assert repr((report, sides)) == before


@pytest.mark.parametrize(
    "patch",
    [
        {"ok": 1},
        {"state": "error"},
        {"complete": False},
        {"complete": "true"},
        {"changes": []},
        {"changes": [None]},
        {"counts": {}},
        {"source": None},
    ],
)
def test_bad_envelopes(report, sides, patch):
    assert comparison_seeds(report | patch, **sides) == {
        "status": "invalid_comparison",
        "matches": [],
        "unresolved": [],
        "evidence": {},
    }


@pytest.mark.parametrize(
    "patch",
    [
        {"case_only": True},
        {"action": "unknown"},
        {"kind": "schema"},
        {"schema": ""},
        {"name": []},
        {"destructive": 1},
    ],
)
def test_bad_change_rejects_entire_comparison(report, sides, patch):
    report["changes"][-1].update(patch)
    assert comparison_seeds(report, **sides)["status"] == "invalid_comparison"


def test_empty_partial_is_not_no_diff(report):
    report["changes"] = []
    report["counts"] = dict.fromkeys(report["counts"], 0)
    report["complete"] = False
    assert comparison_seeds(report)["status"] == "invalid_comparison"
    report["complete"] = True
    assert comparison_seeds(report)["evidence"] == {"source": "unknown", "target": "unknown"}
    assert comparison_seeds(report)["status"] == "observed"


@pytest.mark.parametrize(
    "kwargs", [{"fresh": False}, {"single_sql_repo": False}, {"database": "a"}, {"repo": "absent"}, None]
)
def test_unverified_target_withholds_both_halves_of_alter(report, sides, kwargs):
    sides["target"] = replace(sides["target"], **kwargs) if kwargs else None
    result = comparison_seeds(report, **sides)
    assert result["status"] == "unresolved"
    assert result["matches"] == [{"index": 2, "action": "add", "source": "view:dbo.widgetview"}]
    assert result["unresolved"] == [
        {"index": i, "side": "target", "reason": "unverified_side"} for i in (0, 1)
    ]
    assert result["evidence"]["target"] == "unknown"


def test_ambiguity_and_no_bare_name_fallback(report, sides):
    sides["source"] = side(
        "a",
        node(NodeType.BRONZE_TABLE, "widget"),
        node(NodeType.GOLD_TABLE, "widget"),
        node(NodeType.VIEW, "widgetview", "other"),
    )
    result = comparison_seeds(report, **sides)
    assert [x["reason"] for x in result["unresolved"]] == ["ambiguous", "missing"]


@pytest.mark.parametrize(
    "kind,object_kind",
    [("trigger", "trigger"), ("function", "scalar_function"), ("function", "table_function")],
)
def test_module_kind_not_guessed(report, sides, kind, object_kind):
    sides["target"].graph.nodes["stored_proc:dbo.legacy"].metadata["object_kind"] = object_kind
    assert comparison_seeds(report, **sides)["unresolved"][0]["reason"] == "kind_mismatch"
    report["changes"][0]["kind"] = kind
    assert comparison_seeds(report, **sides)["status"] == "observed"


def test_stub_and_cross_repo_metadata(report, sides):
    item = sides["source"].graph.nodes["view:dbo.widgetview"]
    item.source_file = ""
    assert comparison_seeds(report, **sides)["unresolved"][0]["reason"] == "unverified_definition"
    item.metadata["repo_key"] = "different"
    assert comparison_seeds(report, **sides)["unresolved"][0]["reason"] == "unverified_side"
