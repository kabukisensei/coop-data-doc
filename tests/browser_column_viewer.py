"""Optional offline Chromium check: pytest tests/browser_column_viewer.py with Playwright installed."""

import os

from playwright.sync_api import sync_playwright
from test_cli import run, setup_workspace


def test_column_picker_offline(tmp_path):
    setup_workspace(tmp_path)
    assert run(["build", "--non-interactive"], tmp_path).exit_code == 0
    assert run(["lineage-view", "--changed", "dbo.fact_sales"], tmp_path).exit_code == 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page(offline=True)
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        for embedded in (False, True):
            page.set_viewport_size({"width": 390 if embedded else 1280, "height": 840})
            page.goto((tmp_path / ("site/lineage.html" if embedded else "lineage-view/index.html")).as_uri())
            screen = page.frame_locator("#coop-lineage-frame") if embedded else page
            screen.locator("#lvColumns summary").press("Enter")
            obj = screen.locator("#lvObject")
            obj.select_option("view:sales.dim_customer")
            col = screen.locator("#lvColumn")
            col.select_option("latest_order_total")
            trace = screen.locator("#lvTrace")
            text = trace.inner_text().lower()
            assert "dbo.fact_sales.order_total" in text and "silver.invoices.order_total" in text
            assert "dbo.usp_load_fact_sales" in text
            trace.locator("button").first.click()
            screen.locator('.lin-nav-item.active[data-id="gold_table:dbo.fact_sales"]').wait_for()
            if not embedded:
                assert screen.locator(".lv-edited").count() > 0
                assert screen.locator(".lv-affected").count() > 0
            obj.select_option("view:sales.v_orders_star")
            assert col.is_disabled() and "Unknown" in trace.inner_text()
            assert not errors
        browser.close()


def test_declared_column_unknown_and_cycles(tmp_path):
    from test_column_viewer import make_node, read

    from coop_data_doc.graph import LineageGraph, NodeType
    from coop_data_doc.render.lineage_view import write_lineage_view

    graph = LineageGraph()
    unusual = "</script><b>label</b>"
    table = graph.add_node(
        make_node(NodeType.GOLD_TABLE, "s", "t", source_file="t.sql", columns=[{"name": unusual}])
    )
    a = graph.add_node(
        make_node(NodeType.VIEW, "s", "a", metadata={"column_lineage": {"x": ["s.b.x", "missing.n"]}})
    )
    b = graph.add_node(make_node(NodeType.VIEW, "s", "b", metadata={"column_lineage": {"x": ["s.a.x"]}}))
    read(graph, a, b)
    read(graph, b, a)
    write_lineage_view(tmp_path, graph, "Smoke")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page(offline=True)
        page.set_default_timeout(4000)
        page.goto((tmp_path / "index.html").as_uri())
        page.locator("#lvColumns summary").click()
        page.select_option("#lvObject", table.id)
        trace = page.locator("#lvTrace")
        assert unusual in trace.inner_text() and "declared table column" in trace.inner_text()
        assert not trace.locator("b").count()
        page.select_option("#lvObject", a.id)
        assert "unresolved" in trace.inner_text() and "already visited" in trace.inner_text()
        browser.close()
