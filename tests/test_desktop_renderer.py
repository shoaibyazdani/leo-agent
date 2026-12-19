"""LEO Agent desktop renderer: static contract, routing and helper unit tests.

The renderer is React 19 bundled by esbuild into one static file the FastAPI
router serves, so it is tested without a browser: Python checks the static
contract and the route, and Node exercises the pure helpers (formatting, the
safe markdown renderer, SSE parsing) by importing the TypeScript sources.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "leo" / "interfaces" / "desktop"
SRC = DESKTOP / "src"
ASSETS = DESKTOP / "assets"

node = shutil.which("node")
needs_node = pytest.mark.skipif(node is None, reason="node is not installed")

VIEWS = ("chat", "tasks", "agents", "skills", "memory", "models", "tools", "computer", "approvals", "integrations", "events", "settings")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def source_stylesheets() -> list[Path]:
    """Hand-written CSS only: the compiled bundle (assets/app/) is build output.

    Tailwind's own preflight and the vendored glass utilities legitimately
    contain raw colours and backdrop-filter declarations; what the rules below
    police is what we write.
    """
    build = ASSETS / "app"
    return [path for path in sorted(ASSETS.rglob("*.css")) if build not in path.parents]


def run_node(script: str) -> str:
    """Run an ESM script in the desktop dir (Node strips TS types natively)."""
    result = subprocess.run([node, "--input-type=module", "-e", script], cwd=DESKTOP, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


def run_bundled(script: str) -> str:
    """Bundle an ESM script (JSX, .tsx, "@/..." imports) with esbuild, then run it."""
    import tempfile

    esbuild = DESKTOP / "node_modules" / ".bin" / "esbuild"
    if not esbuild.exists():
        pytest.skip("esbuild is not installed (run npm install in leo/interfaces/desktop)")
    with tempfile.TemporaryDirectory() as tmp:
        entry = Path(tmp) / "entry.mjs"
        out = Path(tmp) / "out.mjs"
        entry.write_text(script, encoding="utf-8")
        built = subprocess.run(
            [
                str(esbuild), str(entry), "--bundle", "--platform=node", "--format=esm",
                "--jsx=automatic", f"--outfile={out}", f"--alias:@={SRC}",
                f"--log-level=warning",
            ],
            cwd=DESKTOP, capture_output=True, text=True,
        )
        if built.returncode != 0:
            # The checkout may not have the renderer's npm dependencies
            # installed; that is an environment gap, not a renderer defect.
            pytest.skip(f"could not bundle the script: {built.stderr.strip()[:400]}")
        result = subprocess.run([node, str(out)], cwd=DESKTOP, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


# ------------------------------------------------------------------- static


def test_index_references_only_desktop_assets() -> None:
    html = read(DESKTOP / "index.html")
    # The shell is served at /desktop: a relative "assets/x" would resolve to
    # /assets/x, the legacy dashboard mount.
    assert 'href="assets/' not in html and 'src="assets/' not in html
    assert "/desktop/assets/app/styles.css" in html
    assert "/desktop/assets/app/main.js" in html


def test_index_has_no_inline_code() -> None:
    html = read(DESKTOP / "index.html")
    assert "<script>" not in html.replace('<script type="module"', "")
    for handler in ("onclick=", "onload=", "onerror=", "onsubmit="):
        assert handler not in html
    # Exactly one script element, external and a module.
    assert html.count("<script") == 1


def test_shell_lists_every_view_once() -> None:
    shell = read(SRC / "shell" / "Shell.tsx")
    for view in VIEWS:
        assert shell.count(f"id: '{view}'") == 1, view


def test_no_raw_color_literals_outside_tokens() -> None:
    import re

    for path in source_stylesheets():
        if path.name == "tokens.css":
            continue
        hits = re.findall(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(", read(path))
        assert not hits, f"{path.relative_to(ASSETS)}: raw color values {hits[:5]}"


def test_glass_is_the_only_backdrop_filter_owner() -> None:
    import re

    declaration = re.compile(r"^\s*-?(?:webkit-)?backdrop-filter\s*:", re.MULTILINE)
    # glass.css owns the materials; shell.css owns the sidebar, the shell's one
    # glass region. Nothing else may set it.
    owners = {"glass.css", "shell.css"}
    for path in source_stylesheets():
        if path.name == "tokens.css" or path.name in owners:
            continue
        assert not declaration.search(read(path)), path.name
    # The shell owns exactly one glass region (the sidebar): its prefix plus
    # the standard property, once.
    assert read(ASSETS / "shell.css").count("backdrop-filter:") == 2


def test_ambient_layer_does_not_collide_with_form_control() -> None:
    # `.field` is the shared input class; the ambient background must not use it.
    assert ".app-field" in read(ASSETS / "shell.css")
    assert ".field {" not in read(ASSETS / "shell.css")


def test_motion_tokens_are_not_used_as_durations() -> None:
    # --motion-enter/exit/spring are transition LISTS; inside an animation or
    # transition shorthand they expand to duplicate property names and the
    # parser drops the declaration silently.
    for path in source_stylesheets():
        for token in ("--motion-enter", "--motion-exit", "--motion-spring"):
            assert f"var({token}" not in read(path), f"{path.name} misuses {token}"


def test_no_legacy_brand_names() -> None:
    suffixes = {".py", ".ts", ".tsx", ".css", ".html", ".js", ".mjs", ".json"}
    for path in list(DESKTOP.rglob("*")) + [DESKTOP / "build.mjs"]:
        if not path.is_file() or path.suffix not in suffixes:
            continue
        if "node_modules" in path.parts or path.name == "package-lock.json":
            continue
        text = read(path).lower()
        assert "hermes" not in text and "openclaw" not in text, path


def test_renderer_uses_no_node_apis() -> None:
    # The renderer bundle runs in a sandboxed renderer: no node built-ins, no
    # process globals. build.mjs is the only file that may use them.
    for path in sorted(SRC.rglob("*.ts*")):
        if "liquid-glass" in path.parts:
            continue  # vendored, verbatim
        source = read(path)
        for forbidden in ("require(", "process.", "Buffer.", "from 'fs'", 'from "fs"', "from 'node:", 'from "node:'):
            assert forbidden not in source, f"{path.name}: {forbidden}"


def test_untrusted_output_is_never_html() -> None:
    # Model/tool output renders through MarkdownLite (React nodes). No view may
    # inject HTML: no innerHTML, no dangerouslySetInnerHTML.
    for path in sorted((SRC / "views").glob("*.tsx")):
        source = read(path)
        assert "dangerouslySetInnerHTML" not in source, path.name
        assert "innerHTML" not in source, path.name


def test_every_view_module_and_stylesheet_exists() -> None:
    for view in VIEWS:
        assert (SRC / "views" / f"{view}.tsx").is_file(), view
        assert (ASSETS / "views" / f"{view}.css").is_file(), view
        source = read(SRC / "views" / f"{view}.tsx")
        assert "export default" in source, view


def test_views_own_no_shell_files() -> None:
    # A view imports from lib/shell; it never styles the shell itself.
    for view in VIEWS:
        source = read(SRC / "views" / f"{view}.tsx")
        assert "document.body" not in source, view
        assert ".app__body" not in source, view


# ------------------------------------------------------------------- route


def test_router_serves_shell_and_assets() -> None:
    from fastapi.testclient import TestClient

    from leo.interfaces.api import api

    client = TestClient(api)
    shell = client.get("/desktop")
    assert shell.status_code == 200
    assert shell.headers.get("cache-control") == "no-cache"
    # The shell probes this route with HEAD before loading it: a 405 there
    # sends the app to the legacy dashboard instead.
    assert client.head("/desktop").status_code == 200
    assert "/desktop/assets/app/main.js" in shell.text
    asset = client.get("/desktop/assets/tokens.css")
    assert asset.status_code == 200
    assert asset.headers["cache-control"] == "no-cache"
    cached = client.get("/desktop/assets/tokens.css", headers={"If-None-Match": asset.headers["etag"]})
    assert cached.status_code == 304
    assert cached.headers["cache-control"] == "no-cache"
    # No path parameter exists, so traversal is just an unknown asset.
    assert client.get("/desktop/assets/../../api.py").status_code == 404


# -------------------------------------------------------------------- node


@needs_node
def test_markdown_lite_renders_untrusted_text_as_plain_nodes() -> None:
    script = (
        "import { renderToStaticMarkup } from 'react-dom/server';\n"
        "import { MarkdownLite } from '@/lib/markdown';\n"
        "const md = (t) => renderToStaticMarkup(MarkdownLite({ text: t }));\n"
        "const out = {\n"
        "  script: md('<script>alert(1)</script>'),\n"
        "  img: md('<img src=x onerror=alert(1)>'),\n"
        "  link: md('[x](https://a.b/c_d) plain'),\n"
        "  snake: md('a_b_c'),\n"
        "  em: md('use _emphasis_ here'),\n"
        "  js: md('[evil](javascript:alert(1))'),\n"
        "  code: md('code `a*b*c` and *em*'),\n"
        "  fence: md('```py\\nprint(1)\\n```'),\n"
        "};\n"
        "process.stdout.write(JSON.stringify(out));\n"
    )
    out = json.loads(run_bundled(script))
    assert "<script>" not in out["script"] and "&lt;script&gt;" in out["script"]
    assert "<img" not in out["img"]
    assert '<a href="https://a.b/c_d"' in out["link"] and "<em>" not in out["link"]
    assert out["snake"] == "<p>a_b_c</p>"
    assert "<em>emphasis</em>" in out["em"]
    assert "<a" not in out["js"]
    assert "<code>a*b*c</code>" in out["code"] and "<em>em</em>" in out["code"]
    assert "<pre" in out["fence"] and "print(1)" in out["fence"]


@needs_node
def test_stream_sse_parses_frames_and_calls_done_on_error() -> None:
    script = (
        "import { streamSSE } from './src/lib/api.ts';\n"
        "const results = [];\n"
        "const frame = 'data: {\\\"type\\\":\\\"a\\\"}\\n\\n' + 'data: {\\\"type\\\":\\\"b\\\"}\\n\\n';\n"
        "const bytes = new TextEncoder().encode(frame);\n"
        "globalThis.fetch = async () => new Response(new ReadableStream({\n"
        "  start(c) { c.enqueue(bytes.slice(0, 7)); c.enqueue(bytes.slice(7)); c.close(); },\n"
        "}), { status: 200 });\n"
        "let done = false;\n"
        "await streamSSE('/x', {}, { onEvent: (e) => results.push(e.type), onDone: () => { done = true; } }).done;\n"
        "let errorDone = false, error = null;\n"
        "globalThis.fetch = async () => new Response('{\\\"detail\\\":\\\"nope\\\"}', { status: 400 });\n"
        "await streamSSE('/x', {}, { onEvent() {}, onError: (e) => { error = e.message; }, onDone: () => { errorDone = true; } }).done;\n"
        "process.stdout.write(JSON.stringify({ results, done, errorDone, error }));\n"
    )
    out = json.loads(run_node(script))
    assert out["results"] == ["a", "b"], "frames split across chunks must parse"
    assert out["done"] is True
    assert out["errorDone"] is True, "onDone must run even when the request fails"
    assert out["error"] == "nope"


@needs_node
def test_api_refuses_non_local_urls() -> None:
    script = (
        "import { request } from './src/lib/api.ts';\n"
        "let message = '';\n"
        "try { await request('https://example.com/x'); } catch (e) { message = e.message; }\n"
        "process.stdout.write(message);\n"
    )
    assert "non-local" in run_node(script).lower()


@needs_node
def test_format_helpers() -> None:
    script = (
        "import { formatCount, formatBytes, statusTone, relativeTime } from './src/lib/format.ts';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  count: [formatCount(999), formatCount(1200), formatCount(1500000)],\n"
        "  bytes: formatBytes(1536),\n"
        "  tone: [statusTone('completed'), statusTone('failed'), statusTone('pending')],\n"
        "  rel: relativeTime(new Date(Date.now() - 5000).toISOString()),\n"
        "}));\n"
    )
    out = json.loads(run_node(script))
    assert out["count"] == ["999", "1.2k", "1.5M"]
    assert out["bytes"] == "1.5 KB"
    assert out["tone"] == ["success", "danger", "warning"]
    assert out["rel"] == "just now"
