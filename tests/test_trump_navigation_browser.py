"""Offline regression for comparison navigation, when Playwright and Chromium are available."""
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from smartmoney import trump_evidence
from smartmoney.watch_store import refresh
from tests.test_trump_evidence_offline import _snapshot
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client


@pytest.mark.parametrize("prefix,js_enabled,width", [("/fr", True, 390), ("", False, 320)])
def test_filings_and_profiles_load_only_on_request(tmp_path, monkeypatch, prefix, js_enabled, width):
    playwright = pytest.importorskip("playwright.sync_api")
    db = seed(tmp_path)
    refresh(db, tmp_path)
    api = client(tmp_path, monkeypatch)
    path = prefix + "/trump"
    reads = []
    documents = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "test.invalid" or not (url.path == path or url.path.startswith("/assets/")):
            return route.abort()
        if url.path == path:
            reads.append(url.query)
            if route.request.is_navigation_request():
                documents.append(url.query)
        response = api.get(url.path + ("?" + url.query if url.query else ""))
        headers = {k: v for k, v in response.headers if k.lower() not in ("content-length", "transfer-encoding")}
        route.fulfill(status=response.status_code, headers=headers, body=response.data)

    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("No local Chromium installation for Playwright")
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 844}, is_mobile=True,
                                      has_touch=True, java_script_enabled=js_enabled)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.route("**/*", serve)
        page.goto("https://test.invalid" + path + "?base=global")
        summary = page.locator(".gap-summary").inner_text()
        assert reads == ["base=global"]
        assert page.locator(".compare-detail, #profiles article").count() == 0
        link = page.locator("#moves .detail-link").first
        href = link.evaluate("a => a.href")
        assert "base=global" in href and "detail=" in href
        link.click()
        page.wait_for_url(href)
        selected = page.locator("details.security-moves")
        playwright.expect(selected.locator(".compare-detail")).to_be_visible(timeout=5000)
        assert page.locator(".compare-detail").count() == 1
        assert page.locator(".gap-summary").inner_text() == summary
        assert len(reads) == 2 and len(documents) == (1 if js_enabled else 2)
        selected.locator("summary").click()
        playwright.expect(selected.locator(".compare-detail")).to_be_hidden()
        selected.locator("summary").click()
        playwright.expect(selected.locator(".compare-detail")).to_be_visible()
        assert len(reads) == 2
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator(".comparison-intro a[href*='section=profiles']").click()
        page.wait_for_url("**?section=profiles#profiles")
        assert page.locator("#profiles article").count() == 37
        assert page.locator(".compare-detail").count() == 0
        assert len(reads) == 3 and len(documents) == (1 if js_enabled else 3)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


@pytest.mark.parametrize("width,height", [(1440, 900), (768, 1024), (390, 844), (320, 640)])
def test_comparison_changes_in_place_and_keeps_first_result_visible(tmp_path, monkeypatch, width, height):
    playwright = pytest.importorskip("playwright.sync_api")
    db = seed(tmp_path)
    refresh(db, tmp_path)
    api = client(tmp_path, monkeypatch)
    monkeypatch.setattr(trump_evidence, "PAGE_SIZE", 1)
    source = _snapshot(db, date.today().isoformat())
    other = deepcopy(source["issuers"]["AAPL"])
    other.update(cik="0000789019", name="Second fixture", contracts=None)
    other["purchases"]["events"][0]["shares"] = "10"
    source["issuers"]["MSFT"] = other
    (tmp_path / trump_evidence.FILE).write_text(json.dumps(trump_evidence.seal(source)))
    documents = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "test.invalid" or not (url.path == "/fr/trump" or url.path.startswith("/assets/")):
            return route.abort()
        if route.request.is_navigation_request():
            documents.append(url.query)
        response = api.get(url.path + ("?" + url.query if url.query else ""))
        headers = {k: v for k, v in response.headers if k.lower() not in ("content-length", "transfer-encoding")}
        route.fulfill(status=response.status_code, headers=headers, body=response.data)

    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("No local Chromium installation for Playwright")
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        page.set_default_timeout(5000)
        page.route("**/*", serve)
        page.goto("https://test.invalid/fr/trump?level=divergences&sort=purchases&direction=desc#evidence-results")

        def visible(selector):
            page.wait_for_function('!document.querySelector(".trump-watch[aria-busy]")')
            page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            box = page.locator(selector).first.bounding_box()
            assert page.locator(".site-header").bounding_box()["height"] - 1 <= box["y"] < height
            assert len(documents) == 1
            return box["y"]

        def click(selector):
            link = page.locator(selector).first
            href = link.evaluate("a => a.href")
            link.click()
            page.wait_for_url(href)

        assert "MSFT" in page.locator("tbody th").inner_text()
        y = visible("thead")
        assert page.locator("thead th").evaluate_all(
            "cells => cells.every(cell => cell.scrollWidth <= cell.clientWidth + 1)")
        click('.evidence-sort[href*="sort=purchases"]')
        after = visible("thead")
        first = page.locator("tbody tr").bounding_box()
        # A taller first result may need more room on a short phone screen.
        if y + page.locator("thead").bounding_box()["height"] + first["height"] <= height:
            assert abs(after - y) < 2
        else:
            assert after < y and first["y"] + first["height"] <= height
        assert "AAPL" in page.locator("tbody th").inner_text()
        assert "Montant croissant" in page.locator('th[aria-sort="ascending"]').inner_text()
        assert "Rang 13F · 1" in page.locator("tbody").inner_text()
        visible("tbody tr")
        click("#divergences > .evidence-pager a")
        visible("#evidence-results")
        assert "MSFT" in page.locator("tbody th").inner_text()
        page.go_back()
        page.wait_for_selector('tbody th a[href*="q=AAPL"]')
        visible("tbody tr")
        click('#evidence-results a[href*="nearby=1"]')
        visible("#evidence-results")
        visible(".nearby-case h3")
        assert page.locator(".nearby-case").count() == 1
        assert page.locator(".nearby-days > div").count() == 15
        page.locator(".nearby-coverage summary").click()
        assert page.locator(".nearby-coverage meter").get_attribute("max") == "2"
        assert page.locator(".nearby-coverage meter").get_attribute("value") == "1"
        assert "MSFT" in page.locator(".nearby-pending a").inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        click(".nearby-pending a")
        visible("#timeline")
        assert "MSFT" in page.locator("#timeline h3").inner_text()
        assert page.locator('.evidence-timeline li[data-kind="purchases"]').count() == 2
        click("#timeline a")
        visible("#evidence-results")
        assert page.locator(".nearby-list, .nearby-list *, .nearby-intro *").evaluate_all(
            "els => els.every(e => e.matches('.sr') || !e.clientWidth || e.scrollWidth <= e.clientWidth + 1)")
        click("#divergences > .evidence-pager a")
        visible("#evidence-results")
        assert "page=2" in page.url
        click(".nearby-detail")
        visible("#timeline")
        assert "from_page=2" in page.url
        assert page.locator(".evidence-timeline img").count() == 0
        click("#timeline a")
        visible("#evidence-results")
        assert "page=2" in page.url
        click(".nearby-table")
        visible("tbody tr")
        click('.evidence-sort[href*="sort=purchases"]')
        visible("thead")
        assert "nearby=1" in page.url
        click('.watch-levels a[href*="level=holdings"]')
        click('.compare-tabs a[href*="view=higher"]')
        visible(".compare-tabs")
        browser.close()


def test_history_and_dated_changes_fit_mobile_and_desktop(tmp_path, monkeypatch):
    from tests.test_trump_obligations_offline import fixture, response
    from tests.test_trump_cftc_offline import install as install_positions
    from smartmoney import trump_evidence_refresh as job

    playwright = pytest.importorskip("playwright.sync_api")
    db, _ = fixture(tmp_path)
    install_positions(tmp_path)
    monkeypatch.setattr(job, "_raw", lambda *a, payload, **kw: response(payload))
    job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    api = client(tmp_path, monkeypatch)

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "test.invalid" or not (url.path in ("/trump", "/fr/trump") or url.path.startswith("/assets/")):
            return route.abort()
        reply = api.get(url.path + ("?" + url.query if url.query else ""))
        route.fulfill(status=reply.status_code, content_type=reply.content_type, body=reply.data)

    with playwright.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("No local Chromium installation for Playwright")
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.route("**/*", serve)
        for width in (320, 1440):
            page.set_viewport_size({"width": width, "height": 850})
            for lang in ("/fr", ""):
                root = "https://test.invalid" + lang + "/trump?level=divergences"
                page.goto(root + "&sort=cross&q=X00")
                assert "180" in page.locator(".federal-close").inner_text()
                page.locator(".evidence-timeline details summary").first.click()
                assert "P1" in page.locator(".evidence-timeline details[open]").inner_text()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                assert page.locator(".federal-history *, .evidence-timeline details").evaluate_all(
                    "els => els.every(e => !e.clientWidth || e.scrollWidth <= e.clientWidth + 1)")
                page.goto(root + "&nearby=1")
                windows = page.locator(".nearby-windows").first.inner_text()
                assert "180" in windows and "203" in windows
                page.locator(".purchase-market summary").first.click()
                assert page.locator(".purchase-market[open]").count() == 1
                page.locator('.watch-levels a[href*="level=markets"]').click()
                page.wait_for_selector(".market-grid")
                assert page.locator(".market-track").count() == 8
                page.locator(".futures header a").first.click()
                page.wait_for_url("**#market-detection-title")
                assert page.locator("#market-detection-title").bounding_box()["y"] < 850
                assert page.locator(".market-grid article").first.evaluate(
                    "el => parseFloat(getComputedStyle(el).paddingLeft) >= 12")
                assert page.locator(".watch-levels *, .futures *").evaluate_all(
                    "els => els.every(e => e.matches('.sr') || !e.clientWidth || e.scrollWidth <= e.clientWidth + 1)")
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()
