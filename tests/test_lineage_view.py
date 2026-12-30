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
