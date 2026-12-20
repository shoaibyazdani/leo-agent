"""Card UI contract spec: static checks plus an optional real-browser DOM check.

The browser test is skipped when Playwright has no installed browser. The static
checks always run, so the shipped assets cannot silently drift from the card
protocol even in a source-only checkout.
"""

from __future__ import annotations

import json
import shutil
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "leo" / "interfaces" / "static"
JS = (STATIC / "ui" / "approvals.js").read_text(encoding="utf-8")
APP = (STATIC / "ui" / "app.js").read_text(encoding="utf-8")
CHAT = (STATIC / "ui" / "conversation" / "chat.js").read_text(encoding="utf-8")
INDEX = (STATIC / "index.html").read_text(encoding="utf-8")


def block(source: str, start: str, end: str) -> str:
    assert start in source, f"missing {start}"
    tail = source.split(start, 1)[1]
    assert end in tail, f"missing {end}"
    return tail.split(end, 1)[0]


def test_shared_renderer_is_loaded_before_both_consumers() -> None:
    approvals = INDEX.index("/assets/ui/approvals.js")
    assert approvals < INDEX.index("/assets/ui/app.js")
    assert approvals < INDEX.index("/assets/ui/conversation/chat.js")


def test_dashboard_renders_cards_and_acks_before_resolving() -> None:
    render = block(APP, "  async function decideScheduleCard(", "  // ---- runtime channel enrollment")
    assert "LEO_APPROVALS.renderCard" in render
    assert ".dataset.resolve" in render  # legacy command rows remain compatible
    decide = block(APP, "  async function decideScheduleCard(", "  function scheduleCardHost(")
    assert "acknowledgeThenResolve" in decide
    assert "renderTerminal" in decide
    assert "approved:" not in decide
    stream = block(APP, "  function ingestEvent(event)", "  function stopEventStream()")
    assert "'approval.presented'" in stream
    assert "refreshApprovals()" in stream
    assert "window.leo.notify(" in stream
    assert "acknowledge(" not in stream


def test_conversation_renders_literal_cards_and_terminal_rewrites() -> None:
    node = block(CHAT, "  function scheduleCardNode(", "  function rewriteScheduleCard(")
    assert "LEO_APPROVALS.renderCard" in node
    assert "LEO_APPROVALS.acknowledge(" in node
    assert "innerHTML" not in node
    bus = block(CHAT, "  function handleBusEvent(event)", "  function scheduleEventStreamRetry()")
    assert "approval.presented" in bus
    assert "approval.resolved" in bus
    assert "rewriteScheduleCard(" in bus
    assert "SCHEDULE_CARD_KINDS" in bus
    sync = block(CHAT, "  async function syncPendingApprovals()", "  function noticeNode(")
    assert "data.cards" in sync
    assert "scheduleCardNode(" in sync


def test_renderer_never_parses_card_text_as_html() -> None:
    render = block(JS, "  function renderCard(", "  async function requestJson(")
    assert "innerHTML" not in render
    assert "body.textContent = view.body;" in render
    assert "paginateText(view.body)" in render
    assert "document.createTextNode(" in render
    resolve = block(JS, "  async function acknowledgeThenResolve(", "  function renderTerminal(")
    assert "await acknowledge(card);" in resolve
    assert "return resolve(card, choice, include);" in resolve


@contextmanager
def _browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as engine:
        bundled = Path(engine.chromium.executable_path)
        executable = None if bundled.exists() else shutil.which("chromium")
        try:
            browser = engine.chromium.launch(executable_path=executable)
        except playwright.Error as exc:
            pytest.skip(f"Chromium unavailable: {exc}")
        try:
            yield browser
        finally:
            browser.close()


def test_browser_renders_literal_prompt_markup_and_every_choice() -> None:
    with _browser() as browser:
        page = browser.new_page()
        page.set_content(f"<div id='host'></div><script>{JS}</script>")
        result = page.evaluate("""() => {
          const host = document.getElementById('host');
          const body = '<img src=x onerror="window.PWNED=1"> literal **text**';
          const view = window.LEO_APPROVALS.renderCard(host, {
            approval_id: 'apr_dom', kind: 'schedule_create', title: '⏰ schedule',
            body, deadline: 'answer within 15 minutes',
            choices: [{value:'once',label:'Allow'},{value:'session',label:'Allow for this chat'},
                      {value:'always',label:'Always allow new jobs'},{value:'deny',label:'Deny'}],
            proposal_digest: 'digest-dom', deny_reason: null,
          });
          const terminal = document.createElement('div');
          window.LEO_APPROVALS.renderTerminal(terminal, {
            approval_id: 'apr_dom', kind: 'schedule_create', title: '⏰ schedule',
            body, status: 'denied', outcome: 'denied', proposal_digest: 'digest-dom',
          }, 'denied');
          return {
            pwned: Boolean(window.PWNED),
            images: host.querySelectorAll('img').length,
            text: host.querySelector('.approval-card__body').textContent,
            choices: [...host.querySelectorAll('button[data-choice]')].map(b => b.dataset.choice),
            deadline: host.querySelector('.approval-card__deadline').textContent,
            digest: host.querySelector('.approval-card__meta').textContent,
            terminal: terminal.textContent,
          };
        }""")
        assert result["pwned"] is False
        assert result["images"] == 0
        assert result["text"] == '<img src=x onerror="window.PWNED=1"> literal **text**'
        assert result["choices"] == ["once", "session", "always", "deny"]
        assert "15 minutes" in result["deadline"]
        assert "digest-dom" in result["digest"]
        assert "denied" in result["terminal"]


def test_browser_pagination_is_lossless_and_deny_reason_is_text() -> None:
    with _browser() as browser:
        page = browser.new_page()
        page.set_content(f"<div id='host'></div><script>{JS}</script>")
        result = page.evaluate("""() => {
          const host = document.getElementById('host');
          const body = Array.from({length: 100}, (_, i) => `line ${i} **literal**`).join('\\n');
          window.LEO_APPROVALS.renderCard(host, {
            approval_id: 'apr_page', kind: 'schedule_edit', title: 'change',
            body, choices: [{value:'once',label:'Allow'},{value:'deny',label:'Deny'}],
            proposal_digest: 'd', deny_reason: 'too large for a banner',
          });
          const more = host.querySelector('.approval-card__more');
          while (more && more.isConnected) more.click();
          return {
            shown: host.querySelector('.approval-card__body').textContent,
            reason: host.querySelector('.approval-card__deny-reason').textContent,
          };
        }""")
        expected = "\n".join(f"line {i} **literal**" for i in range(100))
        assert result["shown"] == expected
        assert result["reason"] == "Reason: too large for a banner"


def test_command_approval_in_chat_and_dashboard() -> None:
    """Exercise the shipped UI with a pending tool, reload and both decision surfaces."""
    rows = []
    decisions = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            return route.fulfill(content_type="text/html", body=INDEX)
        if path.startswith("/assets/"):
            return route.fulfill(path=STATIC / path.removeprefix("/assets/"))
        if path == "/approvals":
            return route.fulfill(json={"approvals": rows})
        if path.endswith("/resolve"):
            approval_id = path.split("/")[2]
            decisions.append((approval_id, route.request.post_data_json))
            rows[:] = [row for row in rows if row["id"] != approval_id]
        if path == "/conversations":
            return route.fulfill(json={"conversations": [{"id": "current", "title": "Active"}]})
        if path == "/conversations/current":
            return route.fulfill(json={"messages": [
                {"role": "tool", "content": json.dumps({"approval_required": "one"})},
                {"role": "tool", "content": json.dumps({"success": False})},
            ]})
        return route.fulfill(json={})

    with _browser() as browser:
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(4000)
        page.add_init_script("localStorage.setItem('leo_chat_conversation', 'current')")
        page.route("**/*", respond)
        page.goto("http://localhost/")
        summary = page.locator(".chat-tool-group > summary")
        summary.wait_for()
        assert "2 calls · 1 blocked · 1 failed" in summary.inner_text()
        assert not page.locator(".chat-tool").first.is_visible()
        for key, owner in [("one", "current"), ("two", "current"), ("other", "elsewhere")]:
            rows.append({"id": key, "action": "shell.run", "metadata": json.dumps({
                "origin_conversation_id": "" if key == "one" else owner, "task_id": "different",
                "command_preview": "echo <example>",
            })})
        page.evaluate("window.LEO.refreshApprovals()")
        card = page.locator('.chat-approval[data-approval-id="one"]')
        card.get_by_text("Approve", exact=True).wait_for()
        page.reload()
        card.get_by_text("Approve", exact=True).wait_for()
        assert page.locator(".chat-approval").count() == 2
        assert "echo <example>" in card.inner_text()
        assert "LEO wants to run a shell command" in card.inner_text()
        assert page.locator("#approval-list .approval").count() == 3
        card.get_by_text("Approve", exact=True).click()
        card.get_by_text("Approved", exact=True).wait_for()
        page.locator('#approval-list [data-resolve="one"]').first.wait_for(state="detached")
        page.locator('[data-view="approvals"]').first.evaluate("el => el.click()")
        page.locator('#approval-list [data-resolve="two"][data-decision="false"]').click()
        page.locator('.chat-approval[data-approval-id="two"] button').first.wait_for(state="detached")
        assert [(key, data["approved"], data["confirm_action"]) for key, data in decisions] == [
            ("one", True, "shell.run"), ("two", False, "shell.run")
        ]


def test_approval_badge_and_notification_from_another_chat() -> None:
    current, background = "current", "background"
    rows = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/":
            return route.fulfill(content_type="text/html", body=INDEX)
        if path.startswith("/assets/"):
            return route.fulfill(path=STATIC / path.removeprefix("/assets/"))
        if path == "/approvals":
            return route.fulfill(json={"approvals": rows})
        if path.startswith("/approvals/") and path.endswith("/resolve"):
            rows[:] = [row for row in rows if row["id"] != path.split("/")[2]]
        if path == "/conversations":
            return route.fulfill(json={"conversations": [
                {"id": current, "title": "Current chat"},
                {"id": background, "title": "Background chat"},
            ]})
        if path.startswith("/conversations/"):
            return route.fulfill(json={"messages": [
                {"role": "user", "content": f"Message from {path.split('/')[2]}"}
            ]})
        return route.fulfill(json={})

    with _browser() as browser:
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(5000)
        page.add_init_script(f"localStorage.setItem('leo_chat_conversation', '{current}')")
        page.context.route("**/*", respond)
        page.goto("http://localhost/")
        page.get_by_text("Message from current", exact=True).wait_for()
        page.evaluate("window.LEO.refreshApprovals()")
        count = page.locator("#nav-approval-count")
        assert not count.is_visible()

        for approval_id, conversation in [("one", background), ("two", current)]:
            rows.append({"id": approval_id, "action": "shell.run", "metadata": json.dumps({
                "origin_conversation_id": conversation,
            })})
        page.evaluate("window.LEO.refreshApprovals()")
        page.get_by_role("button", name="Approvals, 2 pending").wait_for()
        page.evaluate("window.LEO.refreshApprovals()")
        notification = page.locator("#toasts").get_by_role("button", name="Open chat")
        assert notification.count() == 1
        notification.click()
        page.get_by_text("Message from background", exact=True).wait_for()
        card = page.locator('.chat-approval[data-approval-id="one"]')
        card.get_by_role("button", name="Approve").click()
        card.get_by_text("Approved", exact=True).wait_for()
        page.get_by_role("button", name="Approvals, 1 pending").click()
        page.locator("#approval-list").get_by_role("button", name="Open chat").click()
        page.get_by_text("Message from current", exact=True).wait_for()
        page.locator('.chat-approval[data-approval-id="two"]').get_by_role("button", name="Deny").click()
        count.wait_for(state="hidden")

        page.evaluate("""() => {
            const fetchOriginal = window.fetch;
            window.fetch = (input, options) => input === '/chat/stream'
                ? Promise.resolve(new Response(new ReadableStream({ start() {} })))
                : fetchOriginal(input, options);
        }""")
        page.locator("#message").fill("Keep this turn running")
        page.locator("#send").click()
        page.locator("#stop-btn").wait_for()
        rows.append({"id": "three", "action": "shell.run", "metadata": json.dumps({
            "origin_conversation_id": background,
        })})
        page.evaluate("window.LEO.refreshApprovals()")
        with page.expect_popup() as opening:
            notification.click()
        other = opening.value
        other.locator('.chat-approval[data-approval-id="three"]').wait_for(timeout=5000)
        assert page.locator("#stop-btn").is_visible()
        assert page.locator("#chat-title").inner_text() == "Current chat"


def test_chat_schedule_consent_scopes_and_receipt() -> None:
    with _browser() as browser:
        page = browser.new_page()
        page.set_content(f"<div id='host'></div><script>{JS}</script>")
        page.evaluate("""() => {
          window.calls = [];
          window.showCard = (metadata, overrides = {}) => window.LEO_APPROVALS.renderCard(
            document.getElementById('host'), {
              approval_id: 'a', kind: 'schedule_create', title: 'Interview',
              body: 'Runs: 6:20 PM (Asia/Karachi)\\nResult: This chat',
              choices: ['once', 'session', 'always', 'deny'],
              proposal_digest: 'shown', ...overrides
            }, {chat: true, metadata, post: async (url, body) => {
              window.calls.push([url, body]);
              return {status: 'approved'};
            }});
          window.showCard({tier:'T2'});
        }""")
        assert "6:20 PM" in page.locator("#host").inner_text()
        assert page.locator(".schedule-review").count() == 0
        assert not page.locator("[data-choice=always]").is_visible()
        assert not page.locator(".approval-card__meta").is_visible()
        page.get_by_text("Schedule it", exact=True).click()
        assert page.evaluate("window.calls") == [
            ["/approvals/a/ack", {}],
            ["/approvals/a/resolve", {"choice": "once", "confirm_proposal_digest": "shown"}],
        ]
        page.evaluate("showCard({tier:'T3',tier_reason:'runs a script'}, {deny_only:true})")
        assert "runs a script" in page.locator(".schedule-review").inner_text()
        assert page.locator("[data-choice=once]").is_disabled()
        page.get_by_text("No thanks", exact=True).click()
        assert page.evaluate("window.calls.at(-1)[1].choice") == "deny"
        page.evaluate("showCard({}, {jobs:[{index:1,name:'One'},{index:2,name:'Two'}]})")
        page.locator("[data-job-index='1']").uncheck()
        page.get_by_text("Schedule selected", exact=True).click()
        assert page.evaluate("window.calls.at(-1)[1].include") == [2]
