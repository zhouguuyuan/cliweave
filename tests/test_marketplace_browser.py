"""Run the real console against an isolated management API."""
import json
import os
from urllib.parse import urlsplit

import pytest


@pytest.mark.skipif(not os.environ.get('CLIWEAVE_BROWSER'), reason='Set CLIWEAVE_BROWSER to Chromium')
def test_marketplace_browser(tmp_path):
    from fastapi.testclient import TestClient
    from playwright.sync_api import sync_playwright

    from cliweave import market
    from cliweave.accounts import Store
    from cliweave.server import create_app

    store = Store(tmp_path)
    store.add_account('synthetic', 'claude')
    store.add_account('review-only', 'codex', str(tmp_path))
    store.route('example', 'synthetic', 'demo')
    store.record(store.select('example'), 'failed')
    app = create_app(store=store, api_key='client', management_key='admin')
    with TestClient(app) as api, sync_playwright() as playwright:
        def respond(route):
            req = route.request
            assert urlsplit(req.url).hostname == '127.0.0.1'
            res = api.request(req.method, urlsplit(req.url).path, content=req.post_data, headers=req.headers)
            route.fulfill(status=res.status_code, body=res.content, headers=dict(res.headers))

        browser = playwright.chromium.launch(executable_path=os.environ['CLIWEAVE_BROWSER'])
        page = browser.new_page(viewport={'width': 390, 'height': 844})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.set_default_timeout(5000)
        page.route('**/*', respond)
        page.goto('http://127.0.0.1:47321/')
        page.fill('#management-key', 'admin')
        page.click('#access-form button')
        page.wait_for_selector('#connection-state.is-connected', state='attached')
        page.click('#tab-plugins')
        failed = page.locator('[data-plugin="failed-turns"]')
        failed.wait_for()
        guard = page.locator('[data-plugin="weekly-guard"]')
        guard.get_by_text('Install', exact=True).click()
        guard.get_by_text('Enable', exact=True).click()
        page.click('#confirm-submit')
        guard.get_by_text('Assign accounts').click()
        guard.get_by_text('review-only', exact=True).wait_for()
        assert guard.locator('.plugin-deployment-row').count() == 1
        guard.locator('input[value="auth_review"]').check()
        guard.get_by_text('Save', exact=True).click()
        page.get_by_text('review-only: policy deployment saved', exact=False).wait_for()
        assert market.deployed(store, 'weekly-guard') == {'review-only': ['auth_review']}
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        guard.get_by_text('Disable', exact=True).click()
        guard.get_by_text('Enable', exact=True).wait_for()
        page.fill('#plugin-search', 'failed turns')
        assert page.locator('.plugin-row').count() == 1
        failed.get_by_text('Install', exact=True).click()
        failed.get_by_text('Enable', exact=True).click()
        failed.get_by_text('Run report').click()
        page.get_by_text('example via synthetic: failed × 1').wait_for()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        item = {**market.catalog()['text-only'], 'id': 'external', 'name': '<img src=x onerror=alert(1)>'}
        page.set_input_files('#plugin-file', {'name': 'external.json', 'mimeType': 'application/json',
                                              'buffer': json.dumps(item).encode()})
        page.click('#confirm-submit')
        local = page.locator('[data-plugin="external"]')
        local.get_by_text(item['name'], exact=True).wait_for()
        assert local.locator('img').count() == 0
        local.get_by_text('View source').click()
        assert 'tool_count' in local.locator('pre').inner_text()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.set_viewport_size({'width': 1280, 'height': 860})
        local.get_by_text('Enable', exact=True).click()
        page.click('#confirm-submit')
        local.get_by_text('Disable', exact=True).click()
        local.get_by_text('Enable', exact=True).wait_for()
        local.get_by_text('Uninstall').click()
        page.click('#confirm-submit')
        local.wait_for(state='detached')
        page.click('#disconnect')
        assert page.locator('.plugin-row').count() == 0 and not errors
        browser.close()
