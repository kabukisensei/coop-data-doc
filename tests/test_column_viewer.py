"""SQL column evidence is separate from object impact in both viewer modes."""

from test_lineage_view import built_fixture, make_node

from coop_data_doc.graph import Edge, EdgeType, LineageGraph, NodeType
from coop_data_doc.graph.column_trace import source_columns
from coop_data_doc.render.lineage_view import render_page, view_data


def read(graph, reader, source):
    graph.add_edge(Edge(source_id=reader.id, target_id=source.id, edge_type=EdgeType.READS))


def test_fixture_view_proc_trigger_and_star(tmp_path):
    graph, issues = built_fixture(tmp_path)
    data = view_data(graph, issues=issues)
    sql = data["sqlColumns"]
    sale = "gold_table:dbo.fact_sales"
    assert sql["view:sales.dim_customer"]["steps"]["latest_order_total"][0]["node"] == sale
    assert sql[sale]["steps"]["order_total"][0]["writer"] == "stored_proc:dbo.usp_load_fact_sales"
    assert (
        sql["gold_table:audit.fact_sales_log"]["steps"]["sale_id"][0]["writer"]
        == "stored_proc:dbo.tr_fact_sales_audit"
    )
    assert sql["view:sales.v_orders_star"]["partial"]
    assert not any(key.startswith("pbi_table:") for key in sql)
    assert "impact" not in data


def test_ambiguous_missing_and_cycle():
    graph = LineageGraph()
    a = graph.add_node(
        make_node(NodeType.VIEW, "dbo", "v", metadata={"column_lineage": {"x": ["t.x", "z.y", "a.t.x"]}})
    )
    b = graph.add_node(make_node(NodeType.VIEW, "a", "t", metadata={"column_lineage": {"x": ["dbo.v.x"]}}))
    c = graph.add_node(make_node(NodeType.GOLD_TABLE, "b", "t"))
    read(graph, a, b)
    read(graph, a, c)
    read(graph, b, a)
    steps = view_data(graph)["sqlColumns"][a.id]["steps"]["x"]
    assert [s["problem"] for s in steps] == [None, "ambiguous", "unresolved"]
    assert source_columns(graph, a.id, "X") == ["t.x (ambiguous node)", "z.y (unresolved node)"]


def test_multiwriter_resolution_scoped_to_each_reader():
    graph = LineageGraph()
    target = graph.add_node(
        make_node(NodeType.GOLD_TABLE, "dbo", "totals", source_file="t.sql", columns=[{"name": "total"}])
    )
    for schema in ("a", "b"):
        src = graph.add_node(
            make_node(NodeType.GOLD_TABLE, schema, "sales", source_file="s.sql", columns=[{"name": "n"}])
        )
        proc = graph.add_node(
            make_node(
                NodeType.STORED_PROC,
                schema,
                "load",
                metadata={
                    "dml_targets_verified": True,
                    "dml_column_lineage": {target.id: {"total": ["sales.n"]}},
                },
            )
        )
        read(graph, proc, src)
        graph.add_edge(Edge(source_id=proc.id, target_id=target.id, edge_type=EdgeType.WRITES))
    sql = view_data(graph)["sqlColumns"]
    assert not sql[target.id]["base"]
    assert sql[src.id]["base"]
    assert [s["writer"] for s in sql[target.id]["steps"]["total"]] == [
        "stored_proc:a.load",
        "stored_proc:b.load",
    ]
    assert source_columns(graph, target.id, "total") == ["a.sales.n", "b.sales.n"]


def test_old_graph_and_unsafe_column_names():
    graph = LineageGraph()
    col = "</script><b>label</b>"
    node = graph.add_node(make_node(NodeType.VIEW, "dbo", "v", columns=[{"name": col}]))
    data = view_data(graph)
    info = data["sqlColumns"][node.id]
    assert not info["base"] and info["steps"] == {}
    assert col in info["columns"].values()
    assert col not in render_page(data, "Smoke")


def test_insert_requires_reliable_target_order(tmp_path):
    from test_cli import run

    from coop_data_doc.graph.serialize import from_json_file

    sql = tmp_path / "sql"
    sql.mkdir()
    (tmp_path / "coop-data-doc.yml").write_text(
        'repos:\n  sql: {path: ./sql, include: ["**/*.sql"]}\n', encoding="utf-8"
    )
    for name in ["src", "dest"]:
        (sql / f"{name}.sql").write_text(f"CREATE TABLE dbo.{name} (a INT, b INT);", encoding="utf-8")
    for targets, projection, expected in [
        ("", "b, a", None),
        ("", "a AS b, b AS a", None),
        ("(a, b)", "b AS x, a AS x", None),
        ("(a, b)", "b, a", "dbo.src.b"),
    ]:
        (sql / "load.sql").write_text(
            f"CREATE PROCEDURE dbo.loader AS\nINSERT INTO dbo.dest {targets} SELECT {projection} FROM dbo.src;\nGO\n",
            encoding="utf-8",
        )
        for _ in range(2):  # cold and replayed
            assert run(["scan", "--non-interactive"], tmp_path).exit_code == 0
            graph = from_json_file(tmp_path / "data-docs" / "graph.json")
            dest = "gold_table:dbo.dest"
            assert "gold_table:dbo.src" in graph.upstream(dest)
            info = view_data(graph)["sqlColumns"][dest]
            assert not info["base"]
            assert source_columns(graph, dest, "a") == [expected or "dbo.dest.a (unknown mapping)"]
            if expected:
                assert info["steps"]["a"][0]["reference"] == expected
                # Pre-fix graph files have no evidence distinguishing guessed targets.
                del graph.nodes["stored_proc:dbo.loader"].metadata["dml_targets_verified"]
                assert not view_data(graph)["sqlColumns"][dest]["steps"]
            else:
                assert not info["steps"]


def test_writer_read_index_built_once_per_render(monkeypatch):
    from coop_data_doc.graph import column_trace

    graph = LineageGraph()
    mappings = {}
    proc = graph.add_node(
        make_node(
            NodeType.STORED_PROC,
            "dbo",
            "loader",
            metadata={"dml_targets_verified": True, "dml_column_lineage": mappings},
        )
    )
    for i in range(100):
        source = graph.add_node(make_node(NodeType.GOLD_TABLE, "dbo", f"s{i}"))
        dest = graph.add_node(make_node(NodeType.GOLD_TABLE, "dbo", f"d{i}"))
        read(graph, proc, source)
        graph.add_edge(Edge(source_id=proc.id, target_id=dest.id, edge_type=EdgeType.WRITES))
        mappings[dest.id] = {"a": [f"dbo.s{i}.b"]}
    calls = []
    normalize = column_trace.normalize_identifier

    def counted(value):
        calls.append(value)
        return normalize(value)

    monkeypatch.setattr(column_trace, "normalize_identifier", counted)
    data = view_data(graph)
    assert data["sqlColumns"][dest.id]["steps"]["a"][0]["node"] == source.id
    assert calls.count("dbo.s0") == 1
    assert len(calls) <= 500
