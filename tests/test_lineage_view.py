"""The clickable Lineage page: built into the portal from the finished graph,
self-contained (no outside address, works over file://), deterministic, and
honest about what could not be traced."""

import json
import re
from pathlib import Path

import pytest
from test_cli import run, setup_workspace

from coop_data_doc.graph import Edge, EdgeType, LineageGraph, Node, NodeType
from coop_data_doc.graph.serialize import from_json_file
from coop_data_doc.render import lineage_view
from coop_data_doc.render.lineage_view import view_data, write_lineage_view

_DATA_RE = re.compile(r'<script type="application/json" id="coopLineageData">(.*?)</script>', re.DOTALL)


def page_data(page: Path) -> dict:
    """The data the page embeds for the screen, parsed back."""
    found = _DATA_RE.findall(page.read_text(encoding="utf-8"))
    assert len(found) == 1
    return json.loads(found[0])


def built_fixture(tmp_path: Path) -> tuple[LineageGraph, list[dict]]:
    """The fixture estate's graph and diagnostics, as a build leaves them."""
    setup_workspace(tmp_path)
    assert run(["build", "--non-interactive", "--skip-html"], tmp_path).exit_code == 0
    graph = from_json_file(tmp_path / "data-docs" / "graph.json")
    issues = json.loads((tmp_path / "data-docs" / "diagnostics.json").read_text(encoding="utf-8"))["issues"]
    return graph, issues


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def make_node(node_type, schema, name, **kwargs):
    return Node(
        id=Node.make_id(node_type, schema, name), node_type=node_type, name=name, schema_name=schema, **kwargs
    )


# -- the page in the built portal ----------------------------------------------


def test_build_puts_a_lineage_page_in_the_portal_and_links_it_from_the_nav(tmp_path: Path):
    pytest.importorskip("mkdocs")
    setup_workspace(tmp_path)
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    site = tmp_path / "site"

    # the nav of every portal page links the Lineage page
    assert 'href="lineage.html"' in (site / "index.html").read_text(encoding="utf-8")
    wrapper = (site / "lineage.html").read_text(encoding="utf-8")
    # ...which shows the screen in its own document, so its stylesheet and the
    # portal theme's never meet
    assert '<iframe id="coop-lineage-frame"' in wrapper
    assert 'src="lineage-view/index.html"' in wrapper
    screen = site / "lineage-view"
    for asset in ("lineage_widget.js", "lineage_widget.css", "lineage-view.js", "lineage-view.css"):
        assert (screen / "assets" / asset).is_file(), asset
    # the licence travels with the copy of the vendored screen
    assert "Rien Scheerlinck" in (screen / "assets" / "LICENSE-pbi-doc-generator.txt").read_text(
        encoding="utf-8"
    )

    # the embedded data is JSON, and it is the built graph: every object, and
    # no link to or from an id that is not one
    graph = from_json_file(tmp_path / "data-docs" / "graph.json")
    data = page_data(screen / "index.html")
    ids = [n["id"] for n in data["nodes"]]
    assert sorted(ids) == sorted(graph.nodes) and len(ids) == len(set(ids)) == 41
    assert data["edges"]
    assert all(e["from"] in graph.nodes and e["to"] in graph.nodes for e in data["edges"])
    assert data["defaultFocus"] in graph.nodes
    assert {layer["id"] for layer in data["layers"]} == {n["layer"] for n in data["nodes"]}
    # each object links to its own page of the portal, and that page exists
    for node in data["nodes"]:
        assert (screen / node["href"]).resolve().is_file(), node["href"]


def test_links_run_in_data_flow_direction_not_as_authored(tmp_path: Path):
    graph, issues = built_fixture(tmp_path)
    data = view_data(graph, issues=issues)
    links = {(e["from"], e["to"]) for e in data["edges"]}
    # exactly the graph's flow pairs: nothing invented, nothing dropped
    assert links == {e.flow() for e in graph.edges}
    # a proc `reads` a table (authored proc -> table): the data flows table -> proc
    reads = next(e for e in graph.edges if e.edge_type is EdgeType.READS)
    assert (reads.target_id, reads.source_id) in links
    assert [(e["from"], e["to"]) for e in data["edges"]] == sorted(links)


# -- "not traced" is visible ---------------------------------------------------


def test_untraced_objects_are_flagged_listed_and_counted(tmp_path: Path):
    graph, issues = built_fixture(tmp_path)
    out = tmp_path / "view"
    data = write_lineage_view(out, graph, "Test Estate", issues=issues)
    assert data == page_data(out / "index.html")

    why = {u["id"]: u["why"] for u in data["untraced"]}
    # the fixture's unresolved partition source, its unmapped model table, the
    # dynamic-SQL proc and the regex-fallback proc
    assert set(why) == {
        "pbi_table:sales.ext_unresolved",
        "pbi_table:sales.ext_weird",
        "pbi_table:sales.fact_sales",
        "stored_proc:dbo.usp_cursor_legacy",
        "stored_proc:dbo.usp_dynamic_refresh",
    }
    assert "its partition source was not recognised" in why["pbi_table:sales.ext_unresolved"]
    assert any("unresolved_partition_source" in reason for reason in why["pbi_table:sales.ext_unresolved"])
    assert any("dynamic SQL not traced" in reason for reason in why["stored_proc:dbo.usp_dynamic_refresh"])
    assert any("unresolved_reference" in reason for reason in why["pbi_table:sales.fact_sales"])

    # flagged in the graph...
    nodes = {n["id"]: n for n in data["nodes"]}
    for nid in nodes:
        assert ("NOT FULLY TRACED" in nodes[nid]["sub"]) == (nid in why), nid
    assert "Not fully traced:" in nodes["pbi_table:sales.ext_unresolved"]["detail"]
    # ...listed on the page, each with its reasons...
    page = (out / "index.html").read_text(encoding="utf-8")
    listed = page.split('id="lv-untraced"', 1)[1].split("</details>", 1)[0]
    assert "Not fully traced (5)" in listed
    for nid in why:
        assert f'data-lv-focus="{nid}"' in listed
    assert "partition source of ext_unresolved not recognized" in listed
    # ...and counted where the page opens
    banner = page.split('<div class="lv-banner">', 1)[1].split("</div>", 1)[0]
    assert "<b>5</b> objects are not fully traced" in banner
    assert "does not prove" in banner


def test_an_info_diagnostic_does_not_flag_its_object(tmp_path: Path):
    # select_star_view (info) says a view's COLUMNS are not listed; its links are
    # known, so it is not "not traced"
    graph, issues = built_fixture(tmp_path)
    assert any(i["category"] == "select_star_view" for i in issues)
    data = view_data(graph, issues=issues)
    assert "view:sales.v_orders_star" not in {u["id"] for u in data["untraced"]}


def test_markers_in_the_graph_flag_an_object_without_any_diagnostics():
    graph = LineageGraph()
    markers = {
        "unresolved": True,
        "skipped": True,
        "dynamic_sql_untraced": True,
        "pbix_model_opaque": True,
        "declared_model_unresolved": True,
        "unresolved_bindings": [{"entity": "Date"}],
        "unmatched_dax_refs": ["[Ghost]"],
        "cache_review_required": {"k": "sig"},
        "parse_quality": "regex_fallback",
        "source_resolutions": {"k": {"method": "fuzzy", "target": "view:dbo.v", "source": "dbo.v"}},
    }
    for key, value in markers.items():
        graph.add_node(make_node(NodeType.VIEW, "m", key, source_file=f"{key}.sql", metadata={key: value}))
    graph.add_node(
        make_node(NodeType.VIEW, "m", "clean", source_file="clean.sql", metadata={"parse_quality": "ast"})
    )
    data = view_data(graph)
    assert {u["id"] for u in data["untraced"]} == {f"view:m.{key}" for key in markers}
    assert all(u["why"] for u in data["untraced"])
    assert data["diagnostics"] == "not read"


def test_a_link_to_an_object_the_docs_do_not_hold_flags_the_other_end():
    graph = LineageGraph()
    view = graph.add_node(make_node(NodeType.VIEW, "dbo", "v", source_file="v.sql"))
    graph.add_edge(Edge(source_id=view.id, target_id="gold_table:dbo.gone", edge_type=EdgeType.READS))
    data = view_data(graph, issues=[])
    assert data["edges"] == []  # never a link to a card that is not there
    assert data["untraced"] == [
        {"id": view.id, "why": ["it has a link to gold_table:dbo.gone, which is not an object in the docs"]}
    ]


def test_a_diagnostic_that_names_no_object_is_listed_not_dropped(tmp_path: Path):
    graph = LineageGraph()
    graph.add_node(make_node(NodeType.VIEW, "dbo", "v", source_file="v.sql"))
    issues = [
        {
            "severity": "error",
            "category": "encoding_unreadable",
            "file": "broken.sql",
            "message": "not UTF-8 text",
        },
        {"severity": "info", "category": "unclassified_file", "file": "notes.txt", "message": "skipped"},
    ]
    data = write_lineage_view(tmp_path / "view", graph, "P", issues=issues)
    assert data["untraced"] == []
    assert data["unattached"] == [issues[0]]
    page = (tmp_path / "view" / "index.html").read_text(encoding="utf-8")
    assert "Diagnostics that name no single object (1)" in page
    assert "broken.sql" in page and "not UTF-8 text" in page
    assert "<b>1</b> diagnostic names no single object" in page


# -- self-contained, offline, deterministic ------------------------------------


def test_page_and_assets_name_no_outside_address_and_two_builds_are_identical(tmp_path: Path):
    outputs = []
    for name in ("a", "b"):
        ws = tmp_path / name
        ws.mkdir()
        graph, issues = built_fixture(ws)
        write_lineage_view(ws / "view", graph, "Test Estate", issues=issues, doc_base="../")
        outputs.append(tree_bytes(ws / "view"))
    first, second = outputs
    assert sorted(first) == [
        "assets/LICENSE-pbi-doc-generator.txt",
        "assets/lineage-view.css",
        "assets/lineage-view.js",
        "assets/lineage_widget.css",
        "assets/lineage_widget.js",
        "index.html",
    ]
    assert first == second
    for relative, content in first.items():
        assert b"http://" not in content and b"https://" not in content, relative
        assert b"\r" not in content, relative  # LF only, whatever the OS
    # the page loads its own folder's files and nothing else
    page = first["index.html"].decode("utf-8")
    assert re.findall(r'(?:src|href)="([^"]*)"', page.split("<body>", 1)[0]) == [
        "assets/lineage_widget.css",
        "assets/lineage-view.css",
    ]
    assert re.findall(r'<script src="([^"]*)"', page) == [
        "assets/lineage_widget.js",
        "assets/lineage-view.js",
    ]


def test_a_windows_checkout_with_crlf_assets_gives_the_same_bytes(tmp_path: Path, monkeypatch):
    graph, issues = built_fixture(tmp_path)
    write_lineage_view(tmp_path / "lf", graph, "Test Estate", issues=issues)

    crlf = tmp_path / "crlf-assets"
    crlf.mkdir()
    for path in sorted(lineage_view.ASSET_DIR.iterdir()):
        content = path.read_bytes()
        assert b"\r" not in content, path.name  # .gitattributes: LF in every checkout
        (crlf / path.name).write_bytes(content.replace(b"\n", b"\r\n"))
    monkeypatch.setattr(lineage_view, "ASSET_DIR", crlf)
    write_lineage_view(tmp_path / "crlf", graph, "Test Estate", issues=issues)

    assert tree_bytes(tmp_path / "crlf") == tree_bytes(tmp_path / "lf")


def test_rebuild_over_an_existing_folder_is_idempotent(tmp_path: Path):
    graph, issues = built_fixture(tmp_path)
    out = tmp_path / "view"
    write_lineage_view(out, graph, "Test Estate", issues=issues)
    first = tree_bytes(out)
    write_lineage_view(out, graph, "Test Estate", issues=issues)
    assert tree_bytes(out) == first


def test_names_cannot_break_out_of_the_page(tmp_path: Path):
    payload = '</script><script>alert(1)</script><img src=x onerror=alert(2)> & "q"'
    graph = LineageGraph()
    graph.add_node(
        make_node(
            NodeType.VIEW,
            "dbo",
            "v",
            display_name=payload,
            source_file=payload,
            metadata={"dynamic_sql_untraced": True},
        )
    )
    issues = [{"severity": "warning", "category": "dynamic_sql", "file": payload, "message": payload}]
    out = tmp_path / "view"
    data = write_lineage_view(out, graph, payload, issues=issues)
    page = (out / "index.html").read_text(encoding="utf-8")
    # the only script elements are the page's own three, and no markup came in
    assert page.count("<script") == 3 and page.count("</script>") == 3
    assert "<img" not in page and "<script>alert" not in page
    # the data still carries the name, exactly
    assert page_data(out / "index.html") == data
    assert payload in data["nodes"][0]["label"]


def test_lineage_markdown_page_is_written_with_the_docs(tmp_path: Path):
    setup_workspace(tmp_path)
    assert run(["build", "--non-interactive", "--skip-html"], tmp_path).exit_code == 0
    page = (tmp_path / "data-docs" / "lineage.md").read_text(encoding="utf-8")
    assert page.startswith("# Lineage\n")
    assert "manifest.json" in page  # agents are pointed at the data, not the screen
    assert "http://" not in page and "https://" not in page


# -- lineage-view --changed: mark what an edit affects -------------------------

FACT = "gold_table:dbo.fact_sales"

# Which way the data moves along each edge type, written out here from the
# contract (AGENTS.md "Traversal Rules") so the walk below owes nothing to
# Edge.flow() or LineageGraph.downstream().
_TARGET_TO_SOURCE = {"reads", "references", "visualizes"}
_SOURCE_TO_TARGET = {"writes", "feeds", "defines"}


def walk_downstream(graph_json: Path, start: str) -> set[str]:
    raw = json.loads(graph_json.read_text(encoding="utf-8"))
    consumers: dict[str, set[str]] = {}
    for edge in raw["edges"]:
        assert edge["edge_type"] in _TARGET_TO_SOURCE | _SOURCE_TO_TARGET
        if edge["edge_type"] in _TARGET_TO_SOURCE:
            up, down = edge["target_id"], edge["source_id"]
        else:
            up, down = edge["source_id"], edge["target_id"]
        consumers.setdefault(up, set()).add(down)
    seen: set[str] = set()
    todo = [start]
    while todo:
        for nxt in consumers.get(todo.pop(), ()):
            if nxt != start and nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


def built_workspace(tmp_path: Path) -> Path:
    setup_workspace(tmp_path)
    assert run(["build", "--non-interactive", "--skip-html"], tmp_path).exit_code == 0
    return tmp_path


def impact_banner(page: Path) -> str:
    text = page.read_text(encoding="utf-8")
    return text.split('<div class="lv-banner lv-impact">', 1)[1].split("</div>", 1)[0]


def test_editing_the_fact_table_marks_exactly_what_flows_from_it(tmp_path: Path):
    ws = built_workspace(tmp_path)
    result = run(["lineage-view", "--changed", FACT, "--out", "view"], ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)

    walked = walk_downstream(ws / "data-docs" / "graph.json", FACT)
    assert len(walked) == 17 and FACT not in walked
    assert summary["changed"] == [FACT]
    assert summary["affected"] == sorted(walked)  # the edited object is not counted
    assert Path(summary["path"]) == (ws / "view" / "index.html").resolve()

    data = page_data(ws / "view" / "index.html")
    assert data["impact"]["changed"] == [FACT]
    assert data["impact"]["affected"] == sorted(walked)
    assert data["defaultFocus"] == FACT
    for node in data["nodes"]:
        assert ("| EDITED" in node["sub"]) == (node["id"] == FACT), node["id"]
        assert ("| AFFECTED" in node["sub"]) == (node["id"] in walked), node["id"]
    banner = impact_banner(ws / "view" / "index.html")
    assert "Editing <b>1</b> object affects <b>17</b> objects downstream" in banner
    # the whole affected set is listed under the graph (the screen caps its own lists)
    page = (ws / "view" / "index.html").read_text(encoding="utf-8")
    listed = page.split('id="lv-affected"', 1)[1].split("</details>", 1)[0]
    assert "Affected downstream (17)" in listed
    assert all(f'data-lv-focus="{nid}"' in listed for nid in walked)
    # the standalone folder is the same self-contained screen: nothing outside
    for content in tree_bytes(ws / "view").values():
        assert b"http://" not in content and b"https://" not in content and b"\r" not in content


def test_the_walk_follows_data_flow_not_the_authored_direction(tmp_path: Path):
    # A proc `reads` the fact table: authored proc -> table, data table -> proc.
    # Walking edges as authored from the fact table would miss the proc and
    # take in the procs that WRITE it instead.
    ws = built_workspace(tmp_path)
    raw = json.loads((ws / "data-docs" / "graph.json").read_text(encoding="utf-8"))
    readers = {e["source_id"] for e in raw["edges"] if e["target_id"] == FACT and e["edge_type"] == "reads"}
    writers = {e["source_id"] for e in raw["edges"] if e["target_id"] == FACT and e["edge_type"] == "writes"}
    assert readers and writers
    summary = json.loads(run(["lineage-view", "--changed", FACT, "--out", "view"], ws).output)
    assert readers <= set(summary["affected"])
    assert not writers & set(summary["affected"])


def test_changed_takes_ids_and_names_and_several_at_once(tmp_path: Path):
    ws = built_workspace(tmp_path)
    by_id = json.loads(run(["lineage-view", "--changed", FACT, "--out", "v1"], ws).output)
    # a schema-qualified name resolves as `lineage` resolves it
    by_name = json.loads(run(["lineage-view", "--changed", "dbo.Fact_Sales", "--out", "v2"], ws).output)
    assert (by_name["changed"], by_name["affected"]) == (by_id["changed"], by_id["affected"])

    # several objects: after one --changed, or one --changed each
    listed = run(["lineage-view", "--changed", "dbo.fact_sales", "silver.events", "--out", "v3"], ws)
    repeated = run(
        ["lineage-view", "--changed", "silver.events", "--changed", "dbo.fact_sales", "--out", "v4"], ws
    )
    assert listed.exit_code == 0 and repeated.exit_code == 0
    both = json.loads(listed.output)
    assert both["changed"] == [FACT, "silver_table:silver.events"]
    graph_json = ws / "data-docs" / "graph.json"
    union = walk_downstream(graph_json, FACT) | walk_downstream(graph_json, "silver_table:silver.events")
    assert both["affected"] == sorted(union - set(both["changed"]))
    assert (ws / "v3" / "index.html").read_bytes() == (ws / "v4" / "index.html").read_bytes()

    # an edited object downstream of another edited object stays "edited": it
    # is never counted among the affected
    view = "view:sales.dim_customer"
    assert view in by_id["affected"]
    nested = json.loads(run(["lineage-view", "--changed", FACT, view, "--out", "v5"], ws).output)
    assert nested["changed"] == [FACT, view]
    assert nested["affected"] == sorted(set(by_id["affected"]) - {view}) and len(nested["affected"]) == 16


def test_an_ambiguous_name_lists_its_candidates_and_writes_nothing(tmp_path: Path):
    ws = built_workspace(tmp_path)
    result = run(["lineage-view", "--changed", "fact_sales", "--out", "view"], ws)
    assert result.exit_code == 1
    assert "'fact_sales' matches 2 objects" in result.output
    assert "gold_table:dbo.fact_sales" in result.output and "pbi_table:sales.fact_sales" in result.output
    assert not (ws / "view").exists()
    # one good name does not carry a bad one through
    result = run(["lineage-view", "--changed", FACT, "--changed", "dim_customer", "--out", "view"], ws)
    assert result.exit_code == 1
    assert "pbi_table:sales.dim_customer" in result.output and "view:sales.dim_customer" in result.output
    assert not (ws / "view").exists()


def test_an_unknown_name_is_refused(tmp_path: Path):
    ws = built_workspace(tmp_path)
    result = run(["lineage-view", "--changed", "no_such_object_zz", "--out", "view"], ws)
    assert result.exit_code == 1
    assert "no object matching 'no_such_object_zz'" in result.output
    assert not (ws / "view").exists()
    # a file that defines nothing in the docs is refused the same way
    result = run(["lineage-view", "--files", "tables/nope.sql", "--out", "view"], ws)
    assert result.exit_code == 1
    assert "tables/nope.sql" in result.output
    assert not (ws / "view").exists()


def test_the_banner_counts_affected_objects_that_are_not_fully_traced(tmp_path: Path):
    ws = built_workspace(tmp_path)
    # silver.events feeds a proc the parser only followed by regex fallback
    result = run(["lineage-view", "--changed", "silver_table:silver.events", "--out", "view"], ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert summary["affected"] == ["gold_table:dbo.audit_log", "stored_proc:dbo.usp_cursor_legacy"]
    assert summary["untraced"] == {
        "changed": [],
        "affected": ["stored_proc:dbo.usp_cursor_legacy"],
        "other": [
            "pbi_table:sales.ext_unresolved",
            "pbi_table:sales.ext_weird",
            "pbi_table:sales.fact_sales",
            "stored_proc:dbo.usp_dynamic_refresh",
        ],
    }
    banner = impact_banner(ws / "view" / "index.html")
    assert "Editing <b>1</b> object affects <b>2</b> objects downstream" in banner
    assert "<b>1</b> of the affected objects is not fully traced" in banner
    assert "<b>4</b> other objects are not fully traced" in banner
    assert "does not prove" in banner
    data = page_data(ws / "view" / "index.html")
    assert data["impact"]["untraced_affected"] == ["stored_proc:dbo.usp_cursor_legacy"]
    proc = next(n for n in data["nodes"] if n["id"] == "stored_proc:dbo.usp_cursor_legacy")
    assert proc["sub"] == "stored proc | AFFECTED | NOT FULLY TRACED"


def test_an_unresolved_partition_source_shows_in_the_impact_view(tmp_path: Path):
    ws = built_workspace(tmp_path)
    table = "pbi_table:sales.ext_unresolved"
    result = run(["lineage-view", "--changed", table, "--out", "view"], ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert summary["untraced"]["changed"] == [table]
    banner = impact_banner(ws / "view" / "index.html")
    assert "<b>1</b> edited object is not fully traced" in banner
    page = (ws / "view" / "index.html").read_text(encoding="utf-8")
    untraced = page.split('id="lv-untraced"', 1)[1].split("</details>", 1)[0]
    assert f'data-lv-focus="{table}"' in untraced
    assert "its partition source was not recognised" in untraced
    # editing the fact table: nothing downstream is flagged, but the model table
    # whose source is not mapped could load it, and the banner says so
    result = run(["lineage-view", "--changed", FACT, "--out", "view2"], ws)
    summary = json.loads(result.output)
    assert summary["untraced"]["affected"] == []
    assert "pbi_table:sales.fact_sales" in summary["untraced"]["other"]
    banner = impact_banner(ws / "view2" / "index.html")
    assert "None of the affected objects is marked not fully traced" in banner
    assert "<b>5</b> other objects are not fully traced and could depend on what is edited" in banner


def test_files_and_baseline_modes_seed_as_impact_does(tmp_path: Path):
    ws = built_workspace(tmp_path)
    graph_json = ws / "data-docs" / "graph.json"
    # --files alone: the objects those files define are the edited ones
    by_file = json.loads(
        run(["lineage-view", "--files", "tables/dbo.fact_sales.sql", "--out", "v1"], ws).output
    )
    assert by_file["changed"] == [FACT]
    assert by_file["affected"] == sorted(walk_downstream(graph_json, FACT))

    # --baseline: what differs from the baseline graph is the edited set, as
    # `impact --baseline` reports it
    baseline = tmp_path / "baseline.json"
    old = json.loads(graph_json.read_text(encoding="utf-8"))
    old["nodes"]["view:sales.v_orders_star"]["source_file"] = "views/sales/old_name.sql"
    old["nodes"]["view:dbo.dropped"] = {
        "id": "view:dbo.dropped",
        "node_type": "view",
        "name": "dropped",
        "schema_name": "dbo",
    }
    old["edges"].append({"source_id": "view:dbo.dropped", "target_id": FACT, "edge_type": "reads"})
    baseline.write_text(json.dumps(old), encoding="utf-8")
    impact = json.loads(run(["impact", "--baseline", str(baseline)], ws).output)
    result = run(["lineage-view", "--baseline", str(baseline), "--out", "v2"], ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    seeds = set(impact)
    assert seeds == {"view:sales.v_orders_star", "view:dbo.dropped", FACT}
    assert summary["changed"] == sorted(seeds - {"view:dbo.dropped"})
    assert summary["gone"] == ["view:dbo.dropped"]  # in the baseline only: named, never drawn
    assert summary["affected"] == sorted({d for down in impact.values() for d in down} - seeds)
    page = (ws / "v2" / "index.html").read_text(encoding="utf-8")
    assert "No longer in the docs (1)" in page and "view:dbo.dropped" in page
    assert "view:dbo.dropped" not in {n["id"] for n in page_data(ws / "v2" / "index.html")["nodes"]}


def test_git_baseline_mode(tmp_path: Path):
    import subprocess

    from coop_data_doc.graph.serialize import to_json_file

    ws = tmp_path / "ws"
    (ws / "data-docs").mkdir(parents=True)
    (ws / "coop-data-doc.yml").write_text(
        "project_name: test\nrepos: {}\noutput:\n  dir: ./data-docs\n", encoding="utf-8"
    )
    a = make_node(NodeType.VIEW, "dbo", "a")
    b = make_node(NodeType.VIEW, "dbo", "b")
    graph = LineageGraph(nodes={a.id: a, b.id: b})
    to_json_file(graph, ws / "data-docs" / "graph.json")
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "test"],
        ["git", "add", "coop-data-doc.yml", "data-docs/graph.json"],
        ["git", "commit", "-qm", "baseline"],
    ):
        subprocess.run(cmd, cwd=ws, check=True)
    graph.add_edge(Edge(source_id=a.id, target_id=b.id, edge_type=EdgeType.FEEDS))
    to_json_file(graph, ws / "data-docs" / "graph.json")

    result = run(["lineage-view", "--git", "HEAD"], ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    # the new link's upstream end is what changed; the default folder sits beside the docs
    assert (summary["changed"], summary["affected"]) == ([a.id], [b.id])
    assert Path(summary["path"]) == (ws / "lineage-view" / "index.html").resolve()
    assert summary["diagnostics"] == "not read"  # no diagnostics.json beside this graph


def test_without_an_edit_the_folder_is_the_plain_lineage_screen(tmp_path: Path):
    ws = built_workspace(tmp_path)
    result = run(["lineage-view", "--out", "view"], ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert summary["changed"] == [] and summary["affected"] == [] and summary["objects"] == 41
    data = page_data(ws / "view" / "index.html")
    assert "impact" not in data
    assert len(data["untraced"]) == 5  # diagnostics.json beside the graph was read
    assert summary["diagnostics"] == "read"


def test_the_output_folder_is_never_a_source_docs_or_someone_elses_page(tmp_path: Path):
    ws = built_workspace(tmp_path)
    for target in ("sql-repo/view", "data-docs", "data-docs/lineage-view", "site/view", "."):
        result = run(["lineage-view", "--changed", FACT, "--out", target], ws)
        assert result.exit_code == 1, target
        assert "--out" in result.output, target
    assert not (ws / "sql-repo" / "view").exists() and not (ws / "data-docs" / "index.html").exists()
    # a folder that already holds a page this command did not write is left alone
    other = ws / "elsewhere"
    other.mkdir()
    (other / "index.html").write_text("<html>mine</html>", encoding="utf-8")
    result = run(["lineage-view", "--changed", FACT, "--out", "elsewhere"], ws)
    assert result.exit_code == 1
    assert (other / "index.html").read_text(encoding="utf-8") == "<html>mine</html>"
    # its own earlier output is replaced
    assert run(["lineage-view", "--changed", FACT, "--out", "view"], ws).exit_code == 0
    first = (ws / "view" / "index.html").read_bytes()
    assert run(["lineage-view", "--changed", "silver.events", "--out", "view"], ws).exit_code == 0
    assert (ws / "view" / "index.html").read_bytes() != first


def test_lineage_view_needs_a_built_graph(tmp_path: Path):
    setup_workspace(tmp_path)
    result = run(["lineage-view", "--changed", FACT], tmp_path)
    assert result.exit_code == 1
    assert "run `coop-data-doc build` first" in result.output


# -- a removed object: its consumers are affected with nothing left to mark as edited --

GONE = "bronze_table:raw.deleted_feed"
GONE_FILE = "tables/raw.deleted_feed.sql"


def baseline_with_a_removed_feed(ws: Path, reader: str = FACT) -> Path:
    """A baseline graph equal to the built one plus one upstream object, since
    removed, that ``reader`` reads."""
    old = json.loads((ws / "data-docs" / "graph.json").read_text(encoding="utf-8"))
    old["nodes"][GONE] = {
        "id": GONE,
        "node_type": "bronze_table",
        "name": "deleted_feed",
        "schema_name": "raw",
        "source_file": GONE_FILE,
    }
    old["edges"].append({"source_id": reader, "target_id": GONE, "edge_type": "reads"})
    path = ws / "baseline.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    return path


def banner_lines(page: Path) -> list[str]:
    return re.findall(r"<p>(.*?)</p>", impact_banner(page))


@pytest.mark.parametrize("by_file", [False, True], ids=["baseline", "baseline-and-files"])
def test_a_removed_upstream_object_still_has_its_consumers_counted(tmp_path: Path, by_file: bool):
    ws = built_workspace(tmp_path)
    baseline = baseline_with_a_removed_feed(ws)
    args = ["lineage-view", "--baseline", str(baseline), "--out", "view"]
    # --files naming a file only the baseline has is the same removal
    result = run(args + (["--files", GONE_FILE] if by_file else []), ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    consumers = sorted(walk_downstream(ws / "data-docs" / "graph.json", FACT) | {FACT})
    assert len(consumers) == 18
    assert (summary["changed"], summary["gone"], summary["affected"]) == ([], [GONE], consumers)

    page = ws / "view" / "index.html"
    lines = banner_lines(page)
    # the page opens with the count, and says where it comes from
    assert lines[0].startswith("<b>18</b> objects are affected (marked ⚠)")
    assert "from what is no longer in the docs" in lines[0]
    assert "none is marked" not in impact_banner(page).lower()
    assert f"<b>1</b> object the baseline named is no longer in the docs: <code>{GONE}</code>" in lines[1]
    # the not-traced numbers are still there
    assert "None of the affected objects is marked not fully traced." in lines
    assert any(line.startswith("<b>5</b> other objects are not fully traced") for line in lines)
    assert not any("what is edited" in line for line in lines)  # nothing is edited here
    assert "does not prove" in lines[-1]

    data = page_data(page)
    assert data["impact"]["affected"] == consumers and data["impact"]["changed"] == []
    # every affected card carries the mark, and no other card does
    for node in data["nodes"]:
        marked = node["id"] in consumers
        assert ("AFFECTED" in node["sub"].split(" | ")) == marked, node["id"]
        assert node["label"].startswith("⚠ ") == marked, node["id"]
        assert "EDITED" not in node["sub"].split(" | "), node["id"]
    # the screen opens on what the removed object fed, not where a plain page opens
    assert data["defaultFocus"] == FACT
    text = page.read_text(encoding="utf-8")
    assert 'id="lv-edited"' not in text
    affected = text.split('id="lv-affected"', 1)[1].split("</details>", 1)[0]
    assert "Affected downstream (18)" in affected and f'data-lv-focus="{FACT}"' in affected
    assert "an edited object" not in affected
    assert "an object that is no longer in the docs" in affected
    gone = text.split('id="lv-gone"', 1)[1].split("</details>", 1)[0]
    assert "No longer in the docs (1)" in gone and f"<code>{GONE}</code>" in gone
    assert GONE not in {n["id"] for n in data["nodes"]}


def test_one_object_edited_and_one_removed_are_both_in_the_opening_count(tmp_path: Path):
    ws = built_workspace(tmp_path)
    graph_json = ws / "data-docs" / "graph.json"
    edited = "pbi_table:sales.ext_unresolved"
    events = "silver_table:silver.events"
    baseline = baseline_with_a_removed_feed(ws, reader=events)
    result = run(["lineage-view", "--changed", edited, "--baseline", str(baseline), "--out", "view"], ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    from_edit = walk_downstream(graph_json, edited)
    from_removal = walk_downstream(graph_json, events) | {events}
    assert from_edit and from_removal and not from_edit & from_removal
    assert (summary["changed"], summary["gone"]) == ([edited], [GONE])
    assert summary["affected"] == sorted(from_edit | from_removal)

    page = ws / "view" / "index.html"
    lines = banner_lines(page)
    total = len(from_edit | from_removal)
    # one count for both causes: the edit alone does not affect all of them
    assert lines[0].startswith(f"<b>{total}</b> objects are affected (marked ⚠)")
    assert "<b>1</b> edited object (marked ✎, not counted)" in lines[0]
    assert "from what is no longer in the docs" in lines[0]
    assert "Editing <b>1</b> object affects" not in lines[0]
    assert f"<b>1</b> object the baseline named is no longer in the docs: <code>{GONE}</code>" in lines[1]
    # all three not-traced numbers
    assert any(line.startswith("<b>1</b> of the affected objects is not fully traced") for line in lines)
    assert any(line.startswith("<b>1</b> edited object is not fully traced") for line in lines)
    others = len(summary["untraced"]["other"])
    assert others == 3
    assert any(
        line.startswith(f"<b>{others}</b> other objects are not fully traced")
        and "what is edited or no longer in the docs" in line
        for line in lines
    )
    data = page_data(page)
    subs = {n["id"]: n["sub"].split(" | ") for n in data["nodes"]}
    assert "EDITED" in subs[edited] and "AFFECTED" not in subs[edited]
    assert all("AFFECTED" in subs[nid] for nid in from_edit | from_removal)
    assert data["defaultFocus"] == edited  # an edited object is still where the screen opens
    text = page.read_text(encoding="utf-8")
    affected = text.split('id="lv-affected"', 1)[1].split("</details>", 1)[0]
    assert "from an edited object" in affected and "an object that is no longer in the docs" in affected
    assert f"<code>{GONE}</code>" in text.split('id="lv-gone"', 1)[1].split("</details>", 1)[0]


def test_a_removed_object_nothing_reads_leaves_none_affected_and_is_named(tmp_path: Path):
    ws = built_workspace(tmp_path)
    old = json.loads((ws / "data-docs" / "graph.json").read_text(encoding="utf-8"))
    old["nodes"][GONE] = {
        "id": GONE,
        "node_type": "bronze_table",
        "name": "deleted_feed",
        "schema_name": "raw",
    }
    (ws / "baseline.json").write_text(json.dumps(old), encoding="utf-8")
    result = run(["lineage-view", "--baseline", "baseline.json", "--out", "view"], ws)
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert (summary["changed"], summary["affected"], summary["gone"]) == ([], [], [GONE])
    lines = banner_lines(ws / "view" / "index.html")
    assert lines[0] == "No object in the docs is marked as edited, so none is marked as affected."
    assert f"<b>1</b> object the baseline named is no longer in the docs: <code>{GONE}</code>" in lines[1]


def test_pages_without_a_removed_object_say_what_they_said(tmp_path: Path):
    ws = built_workspace(tmp_path)
    graph_json = ws / "data-docs" / "graph.json"
    # no edit asked for: the plain screen
    assert run(["lineage-view", "--out", "plain"], ws).exit_code == 0
    text = (ws / "plain" / "index.html").read_text(encoding="utf-8")
    assert 'class="lv-banner lv-impact"' not in text
    plain = re.findall(r"<p>(.*?)</p>", text.split('<div class="lv-banner">', 1)[1].split("</div>", 1)[0])
    links = len(page_data(ws / "plain" / "index.html")["edges"])
    assert plain == [
        f"<b>41</b> objects, <b>{links}</b> links. Click an object to see what feeds it and what depends on it.",
        (
            '<b>5</b> objects are not fully traced (marked <span class="lv-q">?</span>, listed under the graph): '
            "links to or from them may be missing."
        ),
        (
            "The graph holds the links found in the documented files. "
            "An empty list does not prove that nothing depends on an object."
        ),
    ]
    assert not any(n["label"].startswith(("⚠", "✎")) for n in page_data(ws / "plain" / "index.html")["nodes"])
    # a baseline the build does not differ from: nothing edited, nothing affected
    result = run(["lineage-view", "--baseline", str(graph_json), "--out", "same"], ws)
    summary = json.loads(result.output)
    assert (summary["changed"], summary["affected"], summary["gone"]) == ([], [], [])
    lines = banner_lines(ws / "same" / "index.html")
    assert lines[0] == "No object in the docs is marked as edited, so none is marked as affected."
    assert not any("no longer in the docs" in line for line in lines)
    assert (
        page_data(ws / "same" / "index.html")["defaultFocus"]
        == page_data(ws / "plain" / "index.html")["defaultFocus"]
    )
    # an edit with nothing removed keeps its sentence
    assert run(["lineage-view", "--changed", FACT, "--out", "edit"], ws).exit_code == 0
    lines = banner_lines(ws / "edit" / "index.html")
    assert lines[0] == (
        "Editing <b>1</b> object affects <b>17</b> objects downstream. Edited objects are marked "
        "✎ and are not counted; affected ones are marked ⚠."
    )
    edit = (ws / "edit" / "index.html").read_text(encoding="utf-8")
    assert (
        "<p>Everything the graph says takes its data, directly or through other objects, from an "
        "edited object. Type AFFECTED in the search box to list them beside the graph.</p>"
    ) in edit


def test_with_nothing_edited_the_screen_opens_on_what_the_removed_object_fed():
    hub = make_node(NodeType.GOLD_TABLE, "dbo", "hub")
    hub_views = [make_node(NodeType.VIEW, "dbo", f"hub_v{n}") for n in range(3)]
    fed = make_node(NodeType.VIEW, "dbo", "fed")
    proc = make_node(NodeType.STORED_PROC, "dbo", "usp_from_fed")
    out = make_node(NodeType.GOLD_TABLE, "dbo", "a_result")
    graph = LineageGraph()
    for node in (hub, *hub_views, fed, proc, out):
        graph.add_node(node)
    for view in hub_views:
        graph.add_edge(Edge(source_id=view.id, target_id=hub.id, edge_type=EdgeType.READS))
    graph.add_edge(Edge(source_id=proc.id, target_id=fed.id, edge_type=EdgeType.READS))
    graph.add_edge(Edge(source_id=proc.id, target_id=out.id, edge_type=EdgeType.WRITES))
    assert view_data(graph)["defaultFocus"] == hub.id  # a plain page opens on the best-connected gold table
    impact = lineage_view.Impact(
        affected=tuple(sorted((fed.id, proc.id, out.id))), gone=("bronze_table:raw.x",)
    )
    data = view_data(graph, impact=impact)
    # the affected object no other affected object feeds, though the procedure
    # and the gold table come before it in the screen's column order
    assert [n["id"] for n in data["nodes"]].index(proc.id) < [n["id"] for n in data["nodes"]].index(fed.id)
    assert data["defaultFocus"] == fed.id
    # affected objects that only feed each other: the first of them
    graph.add_edge(Edge(source_id=fed.id, target_id=out.id, edge_type=EdgeType.READS))
    assert view_data(graph, impact=impact)["defaultFocus"] == proc.id


def test_the_banner_names_at_most_ten_removed_objects_and_counts_the_rest(tmp_path: Path):
    view = make_node(NodeType.VIEW, "dbo", "v")
    graph = LineageGraph(nodes={view.id: view})
    gone = tuple(f"bronze_table:raw.t{n:02d}" for n in range(12))
    write_lineage_view(tmp_path, graph, "P", impact=lineage_view.Impact(affected=(view.id,), gone=gone))
    lines = banner_lines(tmp_path / "index.html")
    assert lines[0].startswith("<b>1</b> object is affected (marked ⚠)")
    assert "<b>12</b> objects the baseline named are no longer in the docs: " in lines[1]
    assert [nid in lines[1] for nid in gone] == [True] * 10 + [False] * 2
    assert "and <b>2</b> more (all are listed under the graph)" in lines[1]
    listed = (tmp_path / "index.html").read_text(encoding="utf-8").split('id="lv-gone"', 1)[1]
    assert all(f"<code>{nid}</code>" in listed.split("</details>", 1)[0] for nid in gone)


# -- a diagnostic on one source of a model table loaded from several -----------


def test_a_diagnostic_on_one_source_of_a_model_table_attaches_to_the_table(tmp_path: Path):
    from coop_data_doc.diagnostics import Diagnostics

    table = make_node(NodeType.PBI_TABLE, "sales", "orders", source_file="model/tables/orders.tmdl")
    odd = make_node(NodeType.PBI_TABLE, "sales", "orders #2", source_file="model/tables/orders2.tmdl")
    graph = LineageGraph(nodes={table.id: table, odd.id: odd})
    # the linker names an unmatched source of a several-source table
    # "<node id>#<schema.object>" (linker/resolver.py), and so does diagnostics.json
    keys = [f"{table.id}#dbo.orders_2024", f"{odd.id}#dbo.orders_2025", "pbi_table:sales.missing#dbo.x"]
    issues = Diagnostics(unresolved=keys).to_json()["issues"]
    assert [issue["file"] for issue in issues] == sorted(keys)
    data = write_lineage_view(tmp_path, graph, "P", issues=issues)
    assert data["untraced"] == [
        {
            "id": table.id,
            "why": [f"unresolved_reference: {keys[0]} could not be matched to a SQL object"],
        },
        # a "#" inside the table's own name is not taken for the start of the suffix
        {
            "id": odd.id,
            "why": [f"unresolved_reference: {keys[1]} could not be matched to a SQL object"],
        },
    ]
    # a key whose table the docs do not hold still names no object, and stays listed
    assert [row["file"] for row in data["unattached"]] == [keys[2]]
    page = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "Diagnostics that name no single object (1)" in page
    assert "<b>2</b> objects are not fully traced" in page


# -- the default folder is checked where it really is --------------------------


@pytest.mark.parametrize("target", ["sql-repo", "sql-repo/views", "data-docs", "site"])
def test_a_default_folder_that_is_a_link_into_a_source_or_output_folder_is_refused(
    tmp_path: Path, target: str
):
    ws = built_workspace(tmp_path)
    (ws / "site").mkdir(exist_ok=True)
    before = tree_bytes(ws / target)
    try:
        (ws / "lineage-view").symlink_to(ws / target, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlink capability is unavailable")
    result = run(["lineage-view", "--changed", FACT], ws)
    assert result.exit_code == 1, result.output
    assert "overlaps" in result.output
    # the message says why a folder nobody passed is refused
    assert f"the default folder {ws.resolve() / 'lineage-view'} is a link to it" in result.output.replace(
        "\n", ""
    )
    assert tree_bytes(ws / target) == before  # nothing was written through the link


def test_a_default_folder_that_is_a_link_to_a_folder_of_its_own_is_written_there(tmp_path: Path):
    ws = built_workspace(tmp_path)
    real = tmp_path / "elsewhere-view"
    real.mkdir()
    try:
        (ws / "lineage-view").symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlink capability is unavailable")
    result = run(["lineage-view", "--changed", FACT], ws)
    assert result.exit_code == 0, result.output
    assert Path(json.loads(result.output)["path"]) == (real / "index.html").resolve()
    assert (real / "index.html").is_file()
