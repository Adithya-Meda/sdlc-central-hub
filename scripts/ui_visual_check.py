"""Stage 4 visual UI & DOM asset-wiring verification (with optional Playwright screenshot)."""

from __future__ import annotations

import argparse
import html.parser
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


class _AssetParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self.stylesheets: list[str] = []
        self.inline_event_handlers: list[str] = []
        self.has_csp = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        for k in attr_map:
            if k.lower().startswith("on"):
                self.inline_event_handlers.append(f"<{tag} {k}=...>")
        if tag == "script" and attr_map.get("src"):
            self.scripts.append(attr_map["src"] or "")
        elif tag == "link" and (attr_map.get("rel") or "").lower() == "stylesheet" and attr_map.get("href"):
            self.stylesheets.append(attr_map["href"] or "")
        elif tag == "meta" and (attr_map.get("http-equiv") or "").lower() == "content-security-policy":
            self.has_csp = bool(attr_map.get("content"))


def verify_ui_directory(ui_src_dir: Path) -> dict[str, Any]:
    """Verify HTML CSP, script/stylesheet wiring, and absence of unsafe DOM sinks."""
    index_path = ui_src_dir / "index.html"
    if not index_path.is_file():
        return {"ok": True, "skipped": True, "reason": "no index.html found"}

    html_text = index_path.read_text(encoding="utf-8")
    parser = _AssetParser()
    parser.feed(html_text)

    errors: list[str] = []
    if not parser.has_csp:
        errors.append("index.html is missing a Content-Security-Policy meta tag")
    if parser.inline_event_handlers:
        errors.append(f"inline DOM event handlers violate CSP: {parser.inline_event_handlers[:3]}")

    referenced = {
        Path(src.split("?")[0]).name
        for src in (parser.scripts + parser.stylesheets)
        if not src.startswith(("http://", "https://", "//"))
    }

    for asset in sorted(list(ui_src_dir.glob("*.js")) + list(ui_src_dir.glob("*.css"))):
        if asset.name.endswith(".example.js"):
            continue
        if asset.name not in referenced:
            errors.append(f"unwired frontend asset `{asset.name}` is not referenced in index.html")
        if asset.suffix == ".js":
            js_text = asset.read_text(encoding="utf-8")
            if re.search(r"\.innerHTML\s*=|\bdocument\.write\s*\(", js_text):
                errors.append(f"unsafe DOM sink (`innerHTML`/`document.write`) found in `{asset.name}`")

    return {
        "ok": len(errors) == 0,
        "skipped": False,
        "checked_dir": str(ui_src_dir),
        "referenced_assets": sorted(referenced),
        "errors": errors,
    }


def capture_playwright_screenshot(
    ui_src_dir: Path,
    screenshot_out: Path,
) -> dict[str, Any]:
    """Serve ui_src_dir locally and capture a headless Chromium screenshot if playwright is installed."""
    script = f"""
import http.server, socketserver, threading, sys
from pathlib import Path
try:
    from playwright.sync_api import sync_playwright
except Exception as exc:
    print("PLAYWRIGHT_UNAVAILABLE:" + str(exc))
    sys.exit(0)

root = Path({str(ui_src_dir.resolve())!r})
class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(root), **kwargs)
    def log_message(self, format, *args):
        pass

with socketserver.TCPServer(("127.0.0.1", 0), QuietHandler) as httpd:
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    console_errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={{"width": 1280, "height": 800}})
        page.on("pageerror", lambda err: console_errors.append(str(err)))
        page.goto(f"http://127.0.0.1:{{port}}/index.html", wait_until="domcontentloaded")
        Path({str(screenshot_out.resolve())!r}).parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path={str(screenshot_out.resolve())!r}, full_page=True)
        browser.close()
    httpd.shutdown()
if console_errors:
    print("PAGE_ERRORS:" + "; ".join(console_errors))
    sys.exit(1)
print("SCREENSHOT_OK:" + {str(screenshot_out.resolve())!r})
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=90, check=False)
    out = (proc.stdout or "").strip()
    if "PLAYWRIGHT_UNAVAILABLE:" in out:
        return {"ran": False, "ok": True, "detail": out}
    return {
        "ran": True,
        "ok": proc.returncode == 0,
        "detail": out or (proc.stderr or "").strip(),
        "screenshot": str(screenshot_out) if screenshot_out.is_file() else "",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify UI CSP, asset wiring, and optional visual screenshot.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--ui-dir", type=Path, default=None)
    parser.add_argument("--screenshot-out", type=Path, default=None)
    args = parser.parse_args()

    repo_root = args.repo_root.resolve()
    candidates = [args.ui_dir] if args.ui_dir else [
        repo_root / "services" / "web-ui" / "src",
        repo_root / "src",
        repo_root / "public",
    ]
    ui_dir = next((c for c in candidates if c and (c / "index.html").is_file()), None)
    if not ui_dir:
        result = {"ok": True, "skipped": True, "reason": "no web UI index.html detected"}
        print(json.dumps(result, indent=2))
        return 0

    result = verify_ui_directory(ui_dir)
    if result["ok"] and args.screenshot_out:
        result["visual_check"] = capture_playwright_screenshot(ui_dir, args.screenshot_out)
        if not result["visual_check"]["ok"]:
            result["ok"] = False
            result["errors"].append(result["visual_check"]["detail"])

    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
