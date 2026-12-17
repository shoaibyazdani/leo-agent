"""Real dashboard assets and browser-only Liquid Glass navigation."""
from urllib.parse import urlsplit
import shutil

import pytest
from fastapi.testclient import TestClient

from leo.interfaces.api import api


def test_web_materials_are_served_without_a_renderer_build():
    client = TestClient(api)
    html = client.get("/").text
    for asset in ("/assets/ui/web-glass.css",):
        assert asset in html
        assert client.get(asset).status_code == 200
    assert 'class="chat-composer glass"' in html
    assert 'class="chat-palette glass--sheet"' in html


@pytest.mark.parametrize("with_renderer", [False, True])
def test_browser_glass_view(with_renderer):
    pw = pytest.importorskip("playwright.sync_api")
    client = TestClient(api)
    if with_renderer and client.head("/desktop/assets/app/main.js").status_code != 200:
        pytest.skip("Build the desktop renderer to exercise the shared React view")
    with pw.sync_playwright() as engine:
        try:
            browser = engine.chromium.launch()
        except pw.Error:
            executable = shutil.which("chromium")
            if not executable:
                pytest.skip("Chromium unavailable")
            try:
                browser = engine.chromium.launch(executable_path=executable)
            except pw.Error as exc:
                pytest.skip(f"Chromium unavailable: {exc}")
        page = browser.new_page(reduced_motion="reduce")
        def serve(route):
            path = urlsplit(route.request.url).path
            if not with_renderer and path.startswith("/desktop/assets/app/"):
                return route.fulfill(status=404)
            if path in ("/", "/desktop") or path.startswith(("/assets/", "/desktop/assets/")):
                res = client.request(route.request.method, path)
                return route.fulfill(status=res.status_code, content_type=res.headers.get("content-type"), body=res.content)
            return route.fulfill(status=200, content_type="application/json", body="{}")
        page.route("**/*", serve)
        page.goto("http://leo.test/", wait_until="networkidle")
        assert page.locator("#message").is_editable()
        page.locator("#nav-more-btn").click()
        link = page.locator("#glass-view")
        assert link.is_visible() == with_renderer
        page.emulate_media(forced_colors="active")
        assert page.locator("#chat-form").evaluate("(e) => getComputedStyle(e).backdropFilter") == "none"
        if with_renderer:
            link.click()
            page.get_by_role("navigation", name="Main").wait_for()
            assert page.locator(".cv-composer.glass").count() == 1
            assert page.evaluate("typeof window.leo") == "undefined"
        browser.close()
