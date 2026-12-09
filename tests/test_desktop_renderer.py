"""LEO Agent desktop renderer: static contract, routing and JS unit tests.

The renderer is plain ES modules served by the FastAPI router, so it is
tested without a browser: Python checks the static contract and the route,
and Node exercises the pure helpers (formatting, escaping, SSE parsing).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "leo" / "interfaces" / "desktop"
ASSETS = DESKTOP / "assets"

node = shutil.which("node")
needs_node = pytest.mark.skipif(node is None, reason="node is not installed")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ------------------------------------------------------------------- static


def test_index_references_only_desktop_assets() -> None:
    html = read(DESKTOP / "index.html")
    # The shell is served at /desktop: a relative "assets/x" would resolve to
    # /assets/x, the legacy dashboard mount.
    assert 'href="assets/' not in html and 'src="assets/' not in html
    for name in ("tokens.css", "glass.css", "base.css", "components.css", "app.css", "app.js"):
        assert f"/desktop/assets/{name}" in html, name


def test_index_has_no_inline_code() -> None:
    html = read(DESKTOP / "index.html")
    assert "<script>" not in html.replace("<script type=\"module\"", "")
    for handler in ("onclick=", "onload=", "onerror=", "onsubmit="):
        assert handler not in html
    # Exactly one script element, external and a module.
    assert html.count("<script") == 1


def test_index_lists_every_view_once() -> None:
    html = read(DESKTOP / "index.html")
    for view in (
        "chat", "tasks", "agents", "skills", "memory", "models", "tools",
        "approvals", "integrations", "events", "settings",
    ):
        assert html.count(f'data-view="{view}"') == 1, view


def test_no_raw_color_literals_outside_tokens() -> None:
    import re

    for path in sorted(ASSETS.glob("*.css")):
        if path.name == "tokens.css":
            continue
        source = read(path)
        hits = re.findall(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(", source)
        assert not hits, f"{path.name}: raw color values {hits[:5]}"


def test_glass_is_the_only_backdrop_filter_owner() -> None:
    import re

    declaration = re.compile(r"^\s*-?(?:webkit-)?backdrop-filter\s*:", re.MULTILINE)
    for path in sorted(ASSETS.glob("*.css")):
        if path.name != "glass.css":
            assert not declaration.search(read(path)), path.name


def test_ambient_layer_does_not_collide_with_form_control() -> None:
    # `.field` is the shared input class; the ambient background must not use it.
    assert ".ambient" in read(ASSETS / "glass.css")
    assert ".field {" not in read(ASSETS / "glass.css")
    assert 'class="ambient"' in read(DESKTOP / "index.html")


def test_motion_tokens_are_not_used_as_durations() -> None:
    # --motion-enter/exit/spring are transition LISTS; inside an animation or
    # transition shorthand they expand to duplicate property names and the
    # parser drops the declaration silently.
    for path in (ASSETS / "components.css", ASSETS / "app.css"):
        source = read(path)
        for token in ("--motion-enter", "--motion-exit", "--motion-spring"):
            assert f"var({token}" not in source, f"{path.name} misuses {token}"


def test_no_legacy_brand_names() -> None:
    for path in DESKTOP.rglob("*"):
        if path.is_file() and path.suffix in {".py", ".js", ".css", ".html"}:
            text = read(path).lower()
            assert "hermes" not in text and "openclaw" not in text, path


def test_renderer_uses_no_node_apis() -> None:
    for path in ASSETS.rglob("*.js"):
        source = read(path)
        for forbidden in ("require(", "process.", "Buffer.", "from 'fs'", 'from "fs"'):
            assert forbidden not in source, f"{path.name}: {forbidden}"


def test_every_view_module_and_stylesheet_exists() -> None:
    views = ASSETS / "views"
    for view in (
        "chat", "tasks", "agents", "skills", "memory", "models", "tools",
        "approvals", "integrations", "events", "settings",
    ):
        assert (views / f"{view}.js").is_file(), view
        assert (views / f"{view}.css").is_file(), view
        source = read(views / f"{view}.js")
        assert "export" in source and "mount" in source, view


# ------------------------------------------------------------------- route


def test_router_serves_shell_and_assets() -> None:
    from fastapi.testclient import TestClient

    from leo.interfaces.api import api

    client = TestClient(api)
    shell = client.get("/desktop")
    assert shell.status_code == 200
    assert shell.headers.get("cache-control") == "no-cache"
    assert "/desktop/assets/app.js" in shell.text
    assert client.get("/desktop/assets/tokens.css").status_code == 200
    assert client.get("/desktop/assets/app.js").status_code == 200
    # No path parameter exists, so traversal is just an unknown asset.
    assert client.get("/desktop/assets/../../api.py").status_code == 404


# -------------------------------------------------------------------- JS


@needs_node
def test_js_files_parse() -> None:
    for path in sorted(ASSETS.rglob("*.js")):
        result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, f"{path}: {result.stderr}"


@needs_node
def test_markdown_lite_escapes_and_formats() -> None:
    script = (
        "import { renderMarkdownLite } from './assets/lib/format.js';\n"
        "const out = {\n"
        "  script: renderMarkdownLite('<script>alert(1)</script>'),\n"
        "  img: renderMarkdownLite('<img src=x onerror=alert(1)>'),\n"
        "  link: renderMarkdownLite('[x](https://a.b/c_d) plain'),\n"
        "  snake: renderMarkdownLite('a_b_c'),\n"
        "  em: renderMarkdownLite('use _emphasis_ here'),\n"
        "  js: renderMarkdownLite('[evil](javascript:alert(1))'),\n"
        "  code: renderMarkdownLite('code `a*b*c` and *em*'),\n"
        "};\n"
        "process.stdout.write(JSON.stringify(out));\n"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=DESKTOP, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert "<script>" not in out["script"] and "&lt;script&gt;" in out["script"]
    assert "<img" not in out["img"]
    assert '<a href="https://a.b/c_d"' in out["link"] and "<em>" not in out["link"]
    assert out["snake"] == "<p>a_b_c</p>"
    assert "<em>emphasis</em>" in out["em"]
    assert "<a" not in out["js"]
    assert "<code>a*b*c</code>" in out["code"] and "<em>em</em>" in out["code"]


@needs_node
def test_stream_sse_parses_frames_and_calls_done_on_error() -> None:
    script = (
        "import { streamSSE } from './assets/lib/api.js';\n"
        "const results = [];\n"
        "const frame = 'data: {\"type\":\"a\"}\\n\\n' + 'data: {\"type\":\"b\"}\\n\\n';\n"
        "const bytes = new TextEncoder().encode(frame);\n"
        "globalThis.fetch = async () => new Response(new ReadableStream({\n"
        "  start(c) { c.enqueue(bytes.slice(0, 7)); c.enqueue(bytes.slice(7)); c.close(); },\n"
        "}), { status: 200 });\n"
        "let done = false;\n"
        "await streamSSE('/x', {}, { onEvent: (e) => results.push(e.type), onDone: () => { done = true; } }).done;\n"
        "let errorDone = false, error = null;\n"
        "globalThis.fetch = async () => new Response('{\"detail\":\"nope\"}', { status: 400 });\n"
        "await streamSSE('/x', {}, { onEvent() {}, onError: (e) => { error = e.message; }, onDone: () => { errorDone = true; } }).done;\n"
        "process.stdout.write(JSON.stringify({ results, done, errorDone, error }));\n"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=DESKTOP, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["results"] == ["a", "b"], "frames split across chunks must parse"
    assert out["done"] is True
    assert out["errorDone"] is True, "onDone must run even when the request fails"
    assert out["error"] == "nope"


@needs_node
def test_api_refuses_non_local_urls() -> None:
    script = (
        "import { request } from './assets/lib/api.js';\n"
        "let message = '';\n"
        "try { await request('https://example.com/x'); } catch (e) { message = e.message; }\n"
        "process.stdout.write(message);\n"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", script], cwd=DESKTOP, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "non-local" in result.stdout.lower()
