"""Opt-in Playwright regression using only synthetic management responses."""
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest


@pytest.mark.skipif(not os.environ.get("CLIWEAVE_BROWSER"), reason="Set CLIWEAVE_BROWSER to Chromium")
def test_usage_charts_follow_filters_and_clear_on_disconnect():
    from playwright.sync_api import sync_playwright

    assets = Path(__file__).parents[1] / "cliweave/web"
    rows = [
        dict(account_id="a", alias="review", outcome="success", count=5,
             known_usage_count=5, input_tokens=0, output_tokens=13),
        dict(account_id="b", alias="review", outcome="error", count=2,
             known_usage_count=0, input_tokens=0, output_tokens=0),
        dict(account_id="a", alias="docs", outcome="success", count=3,
             known_usage_count=3, input_tokens=12, output_tokens=7),
    ]

    def respond(route):
        path = urlsplit(route.request.url).path
        assert route.request.method == "GET"
        if path == "/":
            return route.fulfill(path=assets / "console.html")
        if path in {"/assets/console.js", "/assets/console.css"}:
            return route.fulfill(path=assets / Path(path).name)
        assert path.startswith("/v0/management/")
        route.fulfill(json={"data": rows} if path.endswith("/usage") else {})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ["CLIWEAVE_BROWSER"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.route("**/*", respond)
        page.goto("http://127.0.0.1:47321/")
        page.fill("#management-key", "fixture")
        page.click("#access-form button")
        page.wait_for_selector(".coverage-dial")
        assert page.inner_text(".coverage-dial") == "80%"
        assert page.locator("#turns-chart strong").all_text_contents() == ["7", "3"]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator(".flow-graph path").count() == 3
        page.locator(".flow-node").first.click()
        assert page.input_value("#group-usage") == "account_id"
        assert page.locator("#filtered-chart strong").all_text_contents() == ["5", "2"]
        page.click("#clear-endpoint")
        assert page.locator("#usage-list tbody tr td:nth-child(4)").all_text_contents() == ["0", "Unknown", "12"]
        page.select_option("#group-usage", "account_id")
        assert page.locator("#filtered-chart strong").all_text_contents() == ["8", "2"]
        page.fill("#usage-search", "review")
        assert page.locator("#filtered-chart strong").all_text_contents() == ["5", "2"]
        page.click("#disconnect")
        assert page.locator(".turn-row, .coverage-dial, .flow-node").count() == 0
        browser.close()
