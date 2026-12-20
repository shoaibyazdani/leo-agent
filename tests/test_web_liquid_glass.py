"""Real dashboard assets and browser-only Liquid Glass navigation."""
import os
import shutil
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from leo.interfaces.api import api


def test_web_materials_are_served_without_a_renderer_build():
    client = TestClient(api)
    html = client.get("/").text
    assert "/assets/ui/web-glass.css" in html
    assert client.get("/assets/ui/web-glass.css").status_code == 200
    assert 'class="chat-composer glass"' in html
    assert 'class="chat-palette glass--sheet"' in html


def _glass_browser_unavailable(reason):
    if os.environ.get("LEO_REQUIRE_GLASS_BROWSER") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.fixture
def glass_browser():
    try:
        from playwright import sync_api as pw
    except ImportError:
        _glass_browser_unavailable("Playwright unavailable")
    with pw.sync_playwright() as engine:
        try:
            browser = engine.chromium.launch()
        except pw.Error:
            executable = shutil.which("chromium")
            if not executable:
                _glass_browser_unavailable("Chromium unavailable")
            try:
                browser = engine.chromium.launch(executable_path=executable)
            except pw.Error as exc:
                _glass_browser_unavailable(f"Chromium unavailable: {exc}")
        try:
            yield browser
        finally:
            browser.close()


def _open_dashboard(browser, *, with_renderer=False, media_feature=None, routes=None, desktop=False):
    client = TestClient(api)
    if (desktop or with_renderer) and client.head("/desktop/assets/app/main.js").status_code != 200:
        _glass_browser_unavailable("Build the renderer to exercise the shared React view")
    page = browser.new_page(reduced_motion="reduce")

    def serve(route):
        path = urlsplit(route.request.url).path
        if not (desktop or with_renderer) and path.startswith("/desktop/assets/app/"):
            return route.fulfill(status=404)
        if path in ("/", "/desktop") or path.startswith(("/assets/", "/desktop/assets/")):
            res = client.request(route.request.method, path)
            return route.fulfill(
                status=res.status_code, content_type=res.headers.get("content-type"), body=res.content
            )
        return route.fulfill(status=200, content_type="application/json", body="{}")

    page.route("**/*", serve)
    for path, handler in (routes or {}).items():
        page.route("**" + path, handler)
    if desktop:
        page.add_init_script("localStorage.setItem('leo_chat_conversation', 'demo')")
    if media_feature:
        feature, value = media_feature
        # Set the preference before the first paint, not while CSS transitions
        # can still be interpolating the previous background color.
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setEmulatedMedia", {"features": [
            {"name": feature, "value": value},
            {"name": "prefers-reduced-motion", "value": "reduce"},
        ]})
    page.goto("http://leo.test/desktop" if desktop else "http://leo.test/", wait_until="networkidle")
    return page


@pytest.mark.parametrize("with_renderer", [False, True])
def test_browser_glass_view(glass_browser, with_renderer):
    from playwright.sync_api import expect

    page = _open_dashboard(glass_browser, with_renderer=with_renderer)
    assert page.locator("#message").is_editable()
    page.locator("#nav-more-btn").click()
    link = page.locator("#glass-view")
    assert link.is_visible() == with_renderer
    page.emulate_media(forced_colors="active")
    assert page.locator("#chat-form").evaluate("(e) => getComputedStyle(e).backdropFilter") == "none"
    if with_renderer:
        link.click()
        page.get_by_role("navigation", name="Main").wait_for()
        expect(page.locator(".cv-composer.glass")).to_have_count(1)
        assert page.evaluate("typeof window.leo") == "undefined"


@pytest.mark.parametrize(
    ("feature", "value"),
    [("prefers-reduced-transparency", "reduce"), ("prefers-contrast", "more")],
)
def test_browser_glass_accessibility_is_opaque(glass_browser, feature, value):
    page = _open_dashboard(glass_browser, media_feature=(feature, value))
    assert page.evaluate("(query) => matchMedia(query).matches", f"({feature}: {value})")
    page.evaluate(
        """() => {
            const toast = document.createElement('div');
            toast.className = 'toast glass toast--danger';
            document.querySelector('.toast-stack').append(toast);
        }"""
    )
    for selector in (
        "#chat-form", "#command-palette", "#modal-backdrop .modal",
        ".toast--danger", ".rail", ".nav__more-menu", ".menu", "#modal-backdrop",
    ):
        appearance = page.locator(selector).first.evaluate(
            """(element) => {
                const style = getComputedStyle(element);
                const canvas = document.createElement('canvas');
                const pixel = canvas.getContext('2d');
                pixel.fillStyle = style.backgroundColor;
                pixel.fillRect(0, 0, 1, 1);
                return [pixel.getImageData(0, 0, 1, 1).data[3],
                        style.backgroundImage, style.backdropFilter];
            }"""
        )
        assert appearance == [255, "none", "none"], (selector, appearance)


def test_browser_glass_toast_preserves_severity_edge(glass_browser):
    page = _open_dashboard(glass_browser)
    edges = page.evaluate(
        """() => ['success', 'warn', 'danger'].map((kind) => {
            const toast = document.createElement('div');
            toast.className = 'toast glass toast--' + kind;
            const reference = document.createElement('div');
            reference.style.color = 'var(--' + kind + ')';
            const stack = document.querySelector('.toast-stack');
            stack.append(toast, reference);
            const style = getComputedStyle(toast);
            return [style.borderLeftWidth, style.borderLeftColor,
                    getComputedStyle(reference).color];
        })"""
    )
    for width, actual_color, expected_color in edges:
        assert width == "3px"
        assert actual_color == expected_color


def test_chat_model_picker(glass_browser):
    from playwright.sync_api import expect

    health = {"default_provider": "current", "model": "Original", "catalog": [
        {"name": "current", "model": "Original"},
        {"name": "first", "model": "Alpha", "provider": "Local"},
        {"name": "second", "model": "Beta", "provider": "Local"},
        {"name": "disabled", "model": "Beta Plus", "provider": "Local", "enabled": False},
    ]}
    changes = []

    def apply(route):
        changes.append((route.request.method, route.request.post_data_json))
        if len(changes) == 1:
            return route.fulfill(status=503, json={"detail": "Try later"})
        health.update(default_provider="second", model="Beta")
        route.fulfill(json={"model": "Beta", "persisted": True})

    page = _open_dashboard(glass_browser, routes={
        "/health": lambda route: route.fulfill(json=health),
        "/models/default": apply,
    })
    page.locator("#chat-picker").click()
    dialog = page.locator("dialog.leo-picker")
    search = dialog.get_by_role("searchbox")
    rows = dialog.locator("section button")
    submit = dialog.locator("footer button")
    expect(submit).to_be_disabled()
    search.fill("LOCAL")
    expect(rows).to_have_count(2)
    search.press("ArrowDown")
    expect(rows.first).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(rows.last).to_be_focused()
    page.keyboard.press("ArrowUp")
    page.keyboard.press("Enter")
    expect(rows.first).to_have_attribute("aria-pressed", "true")
    search.fill("beta local")
    expect(rows).to_have_count(1)
    search.press("Enter")
    expect(submit).to_be_focused()
    assert changes == []
    submit.click()
    expect(submit).to_have_text("Retry")
    expect(dialog.locator("footer span")).to_contain_text("Try later")
    search.fill("Beta")
    expect(dialog.locator("footer span")).to_have_text("Default for all chats and channels")
    expect(submit).to_have_text("Set default")
    expect(submit).to_be_disabled()
    search.press("Enter")
    submit.click()
    expect(dialog).to_have_count(0)
    expect(page.locator("#chat-picker-label")).to_have_text("Beta")
    assert changes == [("POST", {"provider": "second"})] * 2


@pytest.mark.parametrize("desktop", [False, True])
def test_chat_schedule_poll_preserves_selection(glass_browser, desktop):
    from playwright.sync_api import expect

    rows = []
    cards = []

    def add_schedule(key, metadata):
        rows.append({"id": key, "conversation_id": "demo", "kind": "schedule_create",
                     "metadata": metadata})
        cards.append({"approval_id": key, "kind": "schedule_create", "title": "Interview",
                      "body": "Runs at 6 PM", "choices": ["once", "deny"],
                      "proposal_digest": key, "jobs": [{"index": 1, "name": "One"},
                                                       {"index": 2, "name": "Two"}]})

    if desktop:
        add_schedule("one", {"tier": "T2"})
    page = _open_dashboard(glass_browser, desktop=desktop, routes={
        "/approvals": lambda route: route.fulfill(json={"approvals": rows, "cards": cards}),
        "/conversations/demo": lambda route: route.fulfill(json={"messages": []}),
    })
    if not desktop:
        # Deliver the first request after the empty chat finishes booting.
        add_schedule("one", {"tier": "T2"})
        page.evaluate("window.LEO.refreshApprovals()")
    selector = ".schedule-consent" if desktop else ".chat-approval-card"
    first = page.locator(selector + '[data-approval-id="one"]')
    expect(first.get_by_text("Schedule selected", exact=True)).to_be_visible()
    choice = first.locator('[data-job-index="1"]')
    choice.uncheck()
    # A second card proves a fresh poll was committed, without sleeping.
    add_schedule("two", '{"tier":"T2"}')
    if not desktop:
        page.evaluate("window.LEO.refreshApprovals()")
    expect(page.locator(selector)).to_have_count(2, timeout=8000)
    expect(choice).not_to_be_checked()
    expect(page.locator(".schedule-review")).to_have_count(0)
    expect(page.locator(".cv-approval, .chat-approval")).to_have_count(0)
