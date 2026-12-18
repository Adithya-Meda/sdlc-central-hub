"""Stage 4 Copilot AI UI, CSP, and asset-wiring verification (with optional Playwright screenshot)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from ai_check_runner import run_copilot_json_check


def verify_ui_directory(ui_src_dir: Path) -> dict[str, Any]:
    """Use Copilot AI to audit index.html, JS, and CSS for CSP, wiring, and XSS sinks."""
    index_path = ui_src_dir / "index.html"
    if not index_path.is_file():
        return {"ok": True, "skipped": True, "reason": "no index.html found"}

    assets: dict[str, str] = {}
    for file_path in sorted(ui_src_dir.iterdir()):
        if file_path.is_file() and file_path.suffix in {".html", ".js", ".css"}:
            if file_path.name.endswith(".example.js"):
                continue
            assets[file_path.name] = file_path.read_text(encoding="utf-8", errors="replace")[:12000]

    verdict = run_copilot_json_check(
        check_name="ui-csp-and-wiring-audit",
        instructions=(
            "Return JSON: {\"ok\": true | false, \"referenced_assets\": [\"...\"], \"errors\": [\"...\"]}.\n"
            "Inspect the frontend UI files and fail (`ok: false`) if:\n"
            "1. `index.html` lacks a Content-Security-Policy meta tag or uses inline DOM event handlers (`onclick=`, etc.).\n"
            "2. Any non-template `.js` or `.css` asset in the directory (explicitly ignore `*.example.js` / `*.example.*` files) is not referenced via `<script src=...>` or `<link rel=\"stylesheet\" href=...>` in `index.html`.\n"
            "3. Any JS file uses unsafe DOM sinks (`innerHTML` assignment or `document.write()`)."
        ),
        payload={"ui_dir": str(ui_src_dir), "files": assets},
        required_keys=("ok", "referenced_assets", "errors"),
        repo_root=ui_src_dir,
    )
    return {
        "ok": bool(verdict["ok"]),
        "skipped": False,
        "checked_dir": str(ui_src_dir),
        "referenced_assets": list(verdict.get("referenced_assets") or []),
        "errors": [str(e) for e in (verdict.get("errors") or [])],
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
    parser = argparse.ArgumentParser(description="Verify UI CSP, asset wiring, and visual check via Copilot AI.")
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
