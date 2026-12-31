import json

import pytest

from coop_data_doc.config import Config
from coop_data_doc.crawler import FileEntry, FileKind
from coop_data_doc.graph import LineageGraph, Node, NodeType
from coop_data_doc.linker.cache import CacheEntry, LineageCache
from coop_data_doc.linker.resolver import link_graph
from coop_data_doc.parsers.pbir import parse_pbir_definitions
from coop_data_doc.parsers.sql_objects import parse_sql_objects
from coop_data_doc.parsers.tmdl import parse_tmdl


def entry(tmp_path, rel, text, kind=FileKind.TMDL, repo="powerbi"):
    path = tmp_path / repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return FileEntry(path=rel, abs_path=str(path), repo_key=repo, kind=kind, size=path.stat().st_size)


def test_multiple_partition_sources_all_link(tmp_path):
    text = """table Orders
    partition old = query
        source = SELECT id FROM dbo.orders_2024
    partition current = query
        source = SELECT id FROM dbo.orders_2025
"""
    graph = LineageGraph()
    parse_tmdl([entry(tmp_path, "Sales.SemanticModel/definition/tables/orders.tmdl", text)], graph)
    for name in ("orders_2024", "orders_2025"):
        graph.add_node(
            Node(id=f"gold_table:dbo.{name}", node_type=NodeType.GOLD_TABLE, name=name, schema_name="dbo")
        )
    link_graph(graph, Config(repos={}), LineageCache(tmp_path / "cache.json"), False)
    assert graph.upstream("pbi_table:sales.orders") == [
        "gold_table:dbo.orders_2024",
        "gold_table:dbo.orders_2025",
    ]


@pytest.mark.parametrize("kind", ["VIEW", "TABLE"])
@pytest.mark.parametrize("operation", ["UNION ALL", "EXCEPT", "INTERSECT"])
def test_set_operations_and_ctas_keep_every_dependency(tmp_path, kind, operation):
    text = f"CREATE {kind} dbo.combined AS SELECT id FROM dbo.first {operation} SELECT id FROM dbo.second;"
    graph = LineageGraph()
    parse_sql_objects([entry(tmp_path, "combined.sql", text, FileKind.SQL_FILE, "sql")], graph)
    nid = ("view" if kind == "VIEW" else "gold_table") + ":dbo.combined"
    assert set(graph.upstream(nid)) == {"gold_table:dbo.first", "gold_table:dbo.second"}


def test_changed_source_signature_does_not_apply_old_target(tmp_path):
    from coop_data_doc.linker.resolver import _collect_items

    graph = LineageGraph()
    for name in ("before", "after"):
        graph.add_node(Node(id=f"view:dbo.{name}", node_type=NodeType.VIEW, name=name, schema_name="dbo"))
    node = Node(
        id="pbi_table:sales.orders",
        node_type=NodeType.PBI_TABLE,
        name="orders",
        schema_name="sales",
        metadata={"partition_source": {"schema": "dbo", "object": "before", "raw_kind": "sql_database"}},
    )
    graph.add_node(node)
    signature = _collect_items(graph)[0].source_signature
    cache = LineageCache(tmp_path / "cache.json")
    cache.put(node.id, CacheEntry(target="view:dbo.before", method="interactive", source_signature=signature))
    old_bytes = cache.path.read_bytes()
    node.metadata["partition_source"]["object"] = "after"
    result, warnings = link_graph(graph, Config(repos={}), cache, False)
    assert "view:dbo.before" not in graph.upstream(node.id)
    assert any(w.category == "cache_source_changed" for w in warnings)
    assert cache.path.read_bytes() == old_bytes
    assert cache.mappings[node.id].target == "view:dbo.before"
    assert result.unresolved  # require review, never silently replace a human decision


@pytest.mark.parametrize("separate_repos", [False, True])
def test_same_model_name_collision_is_diagnostic_not_merged(tmp_path, separate_repos):
    graph = LineageGraph()
    entries = [entry(tmp_path, "A/Sales.SemanticModel/definition/tables/one.tmdl", "table One")]
    entries.append(
        entry(
            tmp_path,
            ("Sales" if separate_repos else "B/Sales") + ".SemanticModel/definition/tables/two.tmdl",
            "table Two",
            repo="other" if separate_repos else "powerbi",
        )
    )
    warnings = parse_tmdl(entries, graph)
    assert any(w.category == "identity_collision" for w in warnings)
    assert not ("pbi_table:sales.one" in graph.nodes and "pbi_table:sales.two" in graph.nodes)


def test_report_path_binding_does_not_link_same_basename_elsewhere(tmp_path):
    graph = LineageGraph()
    parse_tmdl(
        [entry(tmp_path, "Other/Sales.SemanticModel/definition/tables/orders.tmdl", "table Orders")], graph
    )
    report = entry(
        tmp_path,
        "Client/Sales.Report/definition.pbir",
        json.dumps({"datasetReference": {"byPath": {"path": "../Sales.SemanticModel"}}}),
        FileKind.PBIR_DEFINITION,
    )
    warnings = parse_pbir_definitions([report], graph)
    assert not graph.upstream("report:sales")
    assert graph.nodes["report:sales"].metadata["declared_model_unresolved"]
    assert any(w.category == "pbir_external_model" for w in warnings)


@pytest.mark.parametrize("name", ["SemanticModel", "Model", "Shared"])
def test_bim_folder_names_separate_models(tmp_path, name):
    from coop_data_doc.parsers.bim import parse_bim

    entries = [
        entry(
            tmp_path,
            f"{folder}/model.bim",
            json.dumps(
                {
                    "name": name,
                    "model": {
                        "tables": [{"name": "Orders", "measures": [{"name": "Count", "expression": "1"}]}]
                    },
                }
            ),
            FileKind.BIM,
        )
        for folder in ("Nested/A", "B.SemanticModel")
    ]
    for order in (entries, entries[::-1]):
        graph = LineageGraph()
        assert not parse_bim(order, graph)
        for key in ("a", "b"):
            assert graph.nodes[f"semantic_model:{key}"].metadata["bim_name"] == name
            assert f"pbi_table:{key}.orders" in graph.nodes
            assert f"measure:{key}.count" in graph.nodes


def test_bim_default_name_collision_names_both_files(tmp_path):
    from coop_data_doc.parsers.bim import parse_bim

    graph = LineageGraph()
    entries = [
        entry(
            tmp_path,
            f"{folder}/Shared/model.bim",
            json.dumps({"name": "SemanticModel", "model": {"tables": [{"name": folder}]}}),
            FileKind.BIM,
        )
        for folder in ("A", "B")
    ]
    warnings = parse_bim(entries, graph)
    collisions = [w for w in warnings if w.category == "identity_collision"]
    assert len(collisions) == 1
    assert collisions[0].file == "B/Shared/model.bim"
    message = collisions[0].message
    assert "'SemanticModel'" in message
    assert "B/Shared/model.bim" in message and "A/Shared/model.bim" in message
    assert "Shared" in message and "folder" in message
    assert 'top-level "name"' in message


def test_identity_collision_rejection_line_says_what_collided():
    # issue #148: `scan rejected:` printed only the file; it now carries the message
    from coop_data_doc.cli import _error_failures, _publication_blockers
    from coop_data_doc.config import ParseWarning

    collision = ParseWarning(
        file="B/model.bim", message="semantic model 'X' is also in A", category="identity_collision"
    )
    unreadable = ParseWarning(file="c.sql", message="locked", category="file_unreadable")
    expected = "identity_collision: B/model.bim: semantic model 'X' is also in A"
    assert _publication_blockers([collision, unreadable]) == [expected, "file_unreadable: c.sql"]
    assert _error_failures([collision]) == [expected]


def test_standalone_bim_same_name_is_not_merged(tmp_path):
    from coop_data_doc.parsers.bim import parse_bim

    graph = LineageGraph()
    entries = [
        entry(
            tmp_path,
            f"{name}.bim",
            json.dumps({"name": "Sales", "model": {"tables": [{"name": name}]}}),
            FileKind.BIM,
        )
        for name in ("one", "two")
    ]
    warnings = parse_bim(entries, graph)
    assert any(w.category == "identity_collision" for w in warnings)
    assert not ("pbi_table:sales.one" in graph.nodes and "pbi_table:sales.two" in graph.nodes)


def test_changed_cache_decision_is_exposed_for_review(tmp_path):
    from coop_data_doc.linker.resolver import _collect_items

    graph = LineageGraph()
    graph.add_node(Node(id="view:dbo.new", node_type=NodeType.VIEW, name="new", schema_name="dbo"))
    table = graph.add_node(
        Node(
            id="pbi_table:sales.orders",
            node_type=NodeType.PBI_TABLE,
            name="orders",
            schema_name="sales",
            metadata={"partition_source": {"schema": "dbo", "object": "new"}},
        )
    )
    cache = LineageCache(tmp_path / "cache.json")
    cache.put(table.id, CacheEntry(target="view:dbo.new", method="interactive", source_signature="old"))
    previous = cache.path.read_bytes()
    pending = []
    result, _ = link_graph(graph, Config(repos={}), cache, True, pending_out=pending)
    assert result.unresolved == [table.id]
    assert pending[0]["source_signature"] == _collect_items(graph)[0].source_signature
    assert pending[0]["candidates"][0]["target"] == "view:dbo.new"
    assert cache.path.read_bytes() == previous


@pytest.mark.parametrize("method", ["external", "skip"])
def test_cache_null_target_roundtrip_preserves_decision(tmp_path, method):
    cache = LineageCache(tmp_path / "cache.json")
    cache.put("table", CacheEntry(target=None, method=method))
    loaded = LineageCache.load(cache.path)
    assert loaded.get("table").method == method
    assert not loaded.warnings


def test_sql_expression_change_is_visible_to_impact(tmp_path):
    from coop_data_doc.graph.diff import diff_graphs

    before, after = LineageGraph(), LineageGraph()
    parse_sql_objects(
        [
            entry(
                tmp_path,
                "first.sql",
                "CREATE VIEW dbo.result AS SELECT id + 1 AS value FROM dbo.input",
                FileKind.SQL_FILE,
                "sql",
            )
        ],
        before,
    )
    parse_sql_objects(
        [
            entry(
                tmp_path,
                "first.sql",
                "CREATE VIEW dbo.result AS SELECT id + 2 AS value FROM dbo.input",
                FileKind.SQL_FILE,
                "sql",
            )
        ],
        after,
    )
    assert "view:dbo.result" in [node.id for node in diff_graphs(before, after).changed_nodes]


# ---- issue #90: comment-like text inside a quoted DAX name -----------------

_DAX_HYPHEN = "SUM('North--South'[Amount]) + SUM('Other'[Amount])"


def _dax_tables_graph():
    graph = LineageGraph()
    for name in ("North--South", "Other"):
        graph.add_node(
            Node(
                id=Node.make_id(NodeType.PBI_TABLE, "fixture", name),
                node_type=NodeType.PBI_TABLE,
                name=name,
                schema_name="fixture",
            )
        )
    return graph


def test_dax_comment_marker_inside_quoted_table_name_keeps_refs():
    from coop_data_doc.parsers.dax import extract_refs

    assert extract_refs(_DAX_HYPHEN) == (set(), {"north--south", "other"})
    assert extract_refs("SUM('A//B'[x]) + SUM('C/*D'[y]) + [M]") == ({"M"}, {"a//b", "c/*d"})
    # a bracketed name is an identifier too, and '' / ]] escapes stay inside the name
    assert extract_refs("SUM(T[a--b]) + [M--N] + 'Bob''s'[c]]d] + [Z]") == (
        {"M--N", "Z"},
        {"t", "bobs"},  # normalize_identifier drops quotes, as on table nodes
    )


def test_dax_real_comments_and_strings_still_ignored():
    from coop_data_doc.parsers.dax import extract_refs

    text = (
        "SUM('Real'[x]) -- SUM('Hidden'[y]) [Gone]\n"
        "+ SUM('After'[z]) // 'Also Hidden'[q]\n"
        "+ IF(\"--'Fake'[f]\" = \"\", [Kept], 0) /* 'Block'[b] */"
    )
    assert extract_refs(text) == ({"Kept"}, {"real", "after"})


def test_dax_quoted_table_with_hyphens_links_measure():
    from coop_data_doc.parsers.dax import link_measures

    graph = _dax_tables_graph()
    graph.add_node(
        Node(
            id="measure:fixture.total",
            node_type=NodeType.MEASURE,
            name="total",
            schema_name="fixture",
            metadata={"dax": _DAX_HYPHEN},
        )
    )
    assert link_measures(graph, "fixture") == []
    assert sorted((e.source_id, e.target_id) for e in graph.edges) == [
        ("measure:fixture.total", "pbi_table:fixture.north--south"),
        ("measure:fixture.total", "pbi_table:fixture.other"),
    ]


def test_dax_quoted_table_with_hyphens_links_calculated_table():
    from coop_data_doc.parsers.dax import link_calculated_tables

    graph = _dax_tables_graph()
    graph.add_node(
        Node(
            id="pbi_table:fixture.combined",
            node_type=NodeType.PBI_TABLE,
            name="combined",
            schema_name="fixture",
            metadata={"partition_calculated": True, "calculated_dax": _DAX_HYPHEN},
        )
    )
    link_calculated_tables(graph, "fixture")
    assert sorted((e.source_id, e.target_id) for e in graph.edges) == [
        ("pbi_table:fixture.combined", "pbi_table:fixture.north--south"),
        ("pbi_table:fixture.combined", "pbi_table:fixture.other"),
    ]


def test_tmdl_measure_on_quoted_table_with_hyphens(tmp_path):
    base = "Sales.SemanticModel/definition/tables/"
    files = {
        "north.tmdl": "table 'North--South'\n    column Amount\n        dataType: decimal\n",
        "other.tmdl": "table Other\n    column Amount\n        dataType: decimal\n",
        "totals.tmdl": f"table Totals\n    measure Total = {_DAX_HYPHEN}\n",
    }
    graph = LineageGraph()
    parse_tmdl([entry(tmp_path, base + name, text) for name, text in files.items()], graph)
    assert set(graph.upstream("measure:sales.total")) == {
        "pbi_table:sales.north--south",
        "pbi_table:sales.other",
    }


def test_bim_build_uses_folder_and_keeps_unique_names(tmp_path):
    from click.testing import CliRunner

    from coop_data_doc.cli import cli

    config = tmp_path / "coop-data-doc.yml"
    config.write_text(
        'project_name: Fixture\nrepos:\n  powerbi: {path: ./powerbi, include: ["**/*.bim"]}\noutput: {dir: ./docs, site_dir: ./site}\n'
    )
    for folder, name in [("A", "SemanticModel"), ("B", "SemanticModel"), ("C", "Metrics")]:
        entry(
            tmp_path,
            f"{folder}/model.bim",
            json.dumps({"name": name, "model": {"tables": [{"name": folder}]}}),
            FileKind.BIM,
        )
    result = CliRunner().invoke(cli, ["build", "--config", str(config), "--non-interactive", "--skip-html"])
    assert result.exit_code == 0, result.output
    nodes = json.loads((tmp_path / "docs/graph.json").read_text())["nodes"]
    assert {"semantic_model:a", "semantic_model:b", "semantic_model:metrics"} <= nodes.keys()


def test_bim_rejects_conflicting_definitions(tmp_path):
    from coop_data_doc.parsers.bim import parse_bim

    def bim(folder, name, table="Orders", filename="model"):
        return entry(
            tmp_path,
            f"{folder}/{filename}.bim",
            json.dumps({"name": name, "model": {"tables": [{"name": table}]}}),
            FileKind.BIM,
        )

    graph = LineageGraph()
    parse_tmdl([entry(tmp_path, "Sales.SemanticModel/definition/tables/a.tmdl", "table A")], graph)
    assert parse_bim([bim("Sales.SemanticModel", "Model")], graph)[0].category == "identity_collision"
    assert parse_bim([bim("Sales.SemanticModel", "Metrics")], graph)[0].category == "identity_collision"
    duplicate = entry(
        tmp_path,
        "A/duplicate.bim",
        json.dumps(
            {"name": "One", "model": {"tables": [{"name": "Dealer's Sales"}, {"name": "Dealers Sales"}]}}
        ),
        FileKind.BIM,
    )
    assert parse_bim([duplicate], LineageGraph())[0].category == "identity_collision"
    for pair in (
        [bim("Sales.EU", "Model"), bim("A", "Sales", "EU.Orders")],
        [bim("C", "Metrics"), bim("B", "", filename="Metrics")],
    ):
        assert parse_bim(pair, LineageGraph())[0].category == "identity_collision"


@pytest.mark.parametrize("duplicate", [False, True])
def test_bim_connections_use_unique_catalog_not_folder(tmp_path, duplicate):
    from coop_data_doc.parsers.bim import parse_bim
    from coop_data_doc.parsers.tmdl import link_composite_models

    graph = LineageGraph()
    folders = ["Sales", "Model"] if duplicate else ["Sales"]
    parse_bim(
        [entry(tmp_path, f"{folder}/model.bim", '{"name":"Model"}', FileKind.BIM) for folder in folders],
        graph,
    )
    report = entry(
        tmp_path,
        "Thin.Report/definition.pbir",
        json.dumps({"datasetReference": {"byConnection": {"connectionString": 'initial catalog="Model"'}}}),
        FileKind.PBIR_DEFINITION,
    )
    assert bool(parse_pbir_definitions([report], graph)) == duplicate
    graph.add_node(
        Node(
            id="pbi_table:other.orders",
            node_type=NodeType.PBI_TABLE,
            schema_name="other",
            name="orders",
            metadata={"model_source": {"model": "Model"}},
        )
    )
    assert bool(link_composite_models(graph)) == duplicate
    for key in ("report:thin", "pbi_table:other.orders"):
        assert graph.upstream(key) == ([] if duplicate else ["semantic_model:sales"])
