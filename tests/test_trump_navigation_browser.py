"""Offline regressions for comparison navigation with local Playwright browsers."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from smartmoney import trump_evidence
from smartmoney.trump_profiles import PROFILES
from smartmoney.watch_store import refresh
from tests.test_trump_evidence_offline import _snapshot
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client


@pytest.mark.parametrize("engine,prefix,width,height,js_enabled", [
    ("chromium", "/fr", 390, 844, True), ("chromium", "", 1440, 900, True),
    ("chromium", "", 768, 1024, True), ("chromium", "/fr", 320, 640, False), ("webkit", "/fr", 390, 844, True),
])
def test_tracker_home_shortcuts_and_rankings(tmp_path, monkeypatch, engine, prefix, width, height, js_enabled):
    from tests.test_trump_context_offline import install, prepared

    playwright = pytest.importorskip("playwright.sync_api")
    install(tmp_path, prepared(tmp_path))
    api = client(tmp_path, monkeypatch)
    home, path = prefix or "/", prefix + "/trump"
    documents = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "test.invalid" or not (url.path in (home, path) or url.path.startswith("/assets/")):
            return route.abort()
        if route.request.is_navigation_request():
            documents.append(url.path)
        reply = api.get(url.path + ("?" + url.query if url.query else ""))
        route.fulfill(status=reply.status_code, content_type=reply.content_type, body=reply.data)

    with playwright.sync_playwright() as pw:
        browser_type = getattr(pw, engine)
        if not Path(browser_type.executable_path).is_file():
            pytest.skip(f"No local {engine} installation for Playwright")
        browser = browser_type.launch()
        page = browser.new_page(viewport={"width": width, "height": height}, java_script_enabled=js_enabled)
        page.set_default_timeout(5000)
        page.route("**/*", serve)

        def check_landing(selector):
            page.wait_for_selector(selector)
            page.evaluate("document.fonts.ready")
            page.wait_for_function('!document.querySelector(".trump-watch[aria-busy]")')
            assert page.locator("#evidence-intro").count() == 1
            assert page.locator(".tracker-rankings [aria-current]").count() == 1
            assert page.locator(".site-header").bounding_box()["height"] <= page.locator("#evidence-intro").bounding_box()["y"]
            assert page.locator(selector).first.bounding_box()["y"] < height
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        for param, selector in (("sort=anomaly", ".anomaly-leaders a"), ("nearby=1", ".nearby-case h3")):
            page.goto("https://test.invalid" + home)
            page.evaluate("document.fonts.ready")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert page.locator(".topnav").evaluate("nav => nav.scrollWidth <= nav.clientWidth")
            assert page.locator(".tracker-feature").bounding_box()["y"] < page.locator(".overview").bounding_box()["y"]
            assert page.locator(".tracker-links small:visible").count() == 2
            # A stretched fund row link used to cover the tracker in WebKit.
            assert page.locator(".tracker-feature a").evaluate_all("""links => links.every(a => {
                const r = a.getClientRects()[0];
                return a.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
            })""")
            if page.locator(".mobile-nav summary").is_visible():
                page.locator(".mobile-nav summary").click()
                assert page.locator(".tracker-nav:visible").get_attribute("href") == path
                page.locator(".mobile-nav summary").click()
            else:
                assert page.locator(".tracker-nav:visible").get_attribute("href") == path
            link = page.locator(f'.tracker-links a[href*="{param}"]')
            rect = link.bounding_box()
            assert rect["y"] + rect["height"] <= height
            link.click()
            check_landing(selector)
            assert param in page.url and "X00" in page.locator(selector).first.inner_text()
        assert documents == [home, path, home, path]
        page.locator('.tracker-rankings a[href*="sort=cross"]').click()
        check_landing('.anomaly-leaders a[href*="sort=cross"]')
        page.locator('.tracker-rankings a[href*="sort=anomaly"]').click()
        check_landing('.anomaly-leaders a[href*="sort=anomaly"]')
        page.locator('.evidence-head a[href="#evidence-results"]').click()
        page.wait_for_url("**#evidence-results")
        first = page.locator(".evidence-table tbody tr").first
        assert "X00" in first.inner_text()
        assert page.locator(".site-header").bounding_box()["height"] <= first.bounding_box()["y"] < height
        assert len(documents) == (4 if js_enabled else 6)
        page.locator('.watch-levels a[href*="level=capital"]').click()
        page.wait_for_selector("#capital-contracts")
        page.locator("#capital-contracts summary").first.click()
        page.locator('.capital-nav a[href="#capital-companies"]').click()
        page.wait_for_selector("#capital-portfolio[open]")
        page.locator('.capital-jumps a[href="#capital-links"]').click()
        page.wait_for_url("**#capital-links")
        assert page.locator("#capital-links").bounding_box()["y"] < height
        assert page.locator("#capital-contracts details[open] .capital-line").count() >= 14
        assert page.locator(".capital-reports").count() >= 8
        assert page.locator(".watch-levels *, .capital *").evaluate_all(
            "els => els.every(e => !e.clientWidth || e.scrollWidth <= e.clientWidth + 1)")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert len(documents) == (4 if js_enabled else 7)
        browser.close()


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
        assert page.locator("#profiles article").count() == len(PROFILES)
        if js_enabled:
            page.locator("#profiles select").select_option("first_roster")
            assert page.locator("#profiles article:visible").count() == 4
            page.locator("#profiles input").fill("Sequoia")
            assert page.locator("#profiles article:visible").get_attribute("id") == "cik-0001607841"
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
    source = _snapshot(db, datetime.now(timezone.utc).date().isoformat())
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
