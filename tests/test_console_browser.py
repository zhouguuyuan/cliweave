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


@pytest.mark.skipif(not os.environ.get("CLIWEAVE_BROWSER"), reason="Set CLIWEAVE_BROWSER to Chromium")
def test_account_node_import_select_and_clear(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from playwright.sync_api import sync_playwright

    from cliweave.accounts import Store
    from cliweave.server import create_app

    monkeypatch.setattr('cliweave.management.subscription', lambda url: [
        {'name': label, 'type': 'http', 'server': 'example.invalid', 'port': 1234} for label in ('East', 'West')])
    store = Store(tmp_path)
    from cliweave import market
    market.install(store, {'id': 'clash-egress'})
    market.configure(store, 'clash-egress', True)
    app = create_app(store=store, api_key='client', management_key='admin')
    with TestClient(app) as api, sync_playwright() as playwright:
        def respond(route):
            req = route.request
            result = api.request(req.method, urlsplit(req.url).path, content=req.post_data, headers=req.headers)
            route.fulfill(status=result.status_code, body=result.content, content_type=result.headers['content-type'])

        browser = playwright.chromium.launch(executable_path=os.environ['CLIWEAVE_BROWSER'])
        page = browser.new_page(viewport={'width': 390, 'height': 844})
        page.set_default_timeout(5000)
        page.route('**/*', respond)
        page.goto('http://127.0.0.1:47321/')
        page.fill('#management-key', 'admin')
        page.click('#access-form button')
        page.wait_for_selector('#connection-state.is-connected', state='attached')
        page.click('#tab-accounts')
        page.click('#add-account-button')
        page.fill('#account-id', 'work')
        page.fill('#account-node-url', 'https://example.invalid/?token=SECRET')
        page.click('#account-node-import')
        page.wait_for_selector('#account-node-hint')
        assert page.input_value('#account-node-url') == page.input_value('#account-node-id') == ''
        assert page.locator('#account-form').evaluate('(el) => el.scrollWidth <= el.clientWidth')
        page.select_option('#account-node-id', label='West')
        page.click('#account-submit')
        page.locator('#account-list').get_by_text('West', exact=True).wait_for()
        page.click('[data-action="edit-account"]')
        assert page.input_value('#account-node-id') == store.accounts()[0]['node_id']
        page.select_option('#account-node-id', label='East')
        page.click('#account-submit')
        page.locator('#account-list').get_by_text('East', exact=True).wait_for()
        page.click('[data-action="edit-account"]')
        saved = page.input_value('#account-node-id')
        page.select_option('#account-node-id', label='West')
        page.once('dialog', lambda dialog: dialog.accept())
        page.click('#account-node-delete')
        page.get_by_text('Node deleted.', exact=True).wait_for()
        assert page.input_value('#account-node-id') == saved
        page.click('#account-submit')
        page.wait_for_selector('#account-modal', state='hidden')
        assert store.accounts()[0]['node_id'] == saved
        page.click('[data-action="edit-account"]')
        page.select_option('#account-node-id', value='')
        page.click('#account-submit')
        page.locator('#account-list').get_by_text('Inherit environment', exact=True).wait_for()
        assert store.account('work').node_config is None
        browser.close()
