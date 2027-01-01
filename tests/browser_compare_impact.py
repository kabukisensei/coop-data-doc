"""Optional Playwright smoke test for the two standalone comparison pages."""

import os

from playwright.sync_api import sync_playwright
from test_cli import run
from test_compare_adapter import report as report  # noqa: PLC0414
from test_compare_impact import prepare


def test_comparison_pages(tmp_path, report):
    args = prepare(tmp_path, report)
    assert run(args + ["--out", "review"], tmp_path).exit_code == 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page(offline=True)
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto((tmp_path / "review/source/index.html").as_uri())
        for label, width in [("source", 1280), ("target", 390)]:
            page.set_viewport_size({"width": width, "height": 820})
            assert f"Comparison: {label}" in page.locator("body").inner_text()
            assert "Coverage: missing" in page.locator("body").inner_text()
            assert page.locator(".lv-edited").count() > 0
            assert "DO_NOT_COPY" not in page.content()
            if label == "source":
                page.locator("#lvColumns summary").click()
                page.locator("#lvObject").select_option("view:dbo.widgetview")
                page.locator("#lvColumn").select_option("id")
                assert "dbo.widget.id" in page.locator("#lvTrace").inner_text().lower()
                page.get_by_role("link", name="View target").click()
        assert not errors
        browser.close()
