"""Safely onboard or upgrade downstream repositories via Pull Requests from repos.csv."""

from __future__ import annotations

import argparse
import csv
import subprocess
import sys
import tempfile
from pathlib import Path

REQUIRED_COLUMNS = {"owner", "repo", "default_branch", "runtime", "autonomy_mode", "pilot"}
VALID_MODES = {"observe_only", "assist", "autonomous"}


def load_and_validate_inventory(csv_path: Path) -> list[dict[str, str]]:
    """Validate repos.csv columns and row values before touching any repository."""
    if not csv_path.is_file():
        raise FileNotFoundError(f"Inventory file not found: {csv_path}")

    rows: list[dict[str, str]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        headers = set(reader.fieldnames or [])
        missing = REQUIRED_COLUMNS - headers
        if missing:
            raise ValueError(f"repos.csv missing required columns: {sorted(missing)}")

        for idx, raw in enumerate(reader, start=2):
            row = {k: (v or "").strip() for k, v in raw.items()}
            if not row["owner"] or not row["repo"]:
                print(f"Skipping row {idx}: missing owner or repo", file=sys.stderr)
                continue
            if row["autonomy_mode"] not in VALID_MODES:
                raise ValueError(
                    f"Row {idx} ({row['owner']}/{row['repo']}): invalid autonomy_mode {row['autonomy_mode']!r}"
                )
            rows.append(row)
    return rows


def build_downstream_config(row: dict[str, str], platform_ref: str) -> dict[str, str]:
    """Generate minimal .github/sdlc-config.yml and thin caller workflow content."""
    sdlc_config = (
        "version: 1\n"
        f"autonomy_mode: {row['autonomy_mode']}\n"
        "ai_engine: copilot\n"
        "branching:\n"
        "  strategy: github_flow\n"
        f"  default_branch: {row['default_branch'] or 'auto'}\n"
        "  commit_style: conventional\n"
        "security_and_quality:\n"
        "  managed_tools: []\n"
        "  watch_workflows: ['*']\n"
        "  fail_on_severity: HIGH\n"
        "deployment:\n"
        f"  runtime: {row['runtime']}\n"
    )
    caller_ci = (
        "name: SDLC Platform\n\n"
        "on:\n"
        "  push:\n"
        f"    branches: [{row['default_branch'] or 'main'}]\n"
        "  pull_request:\n"
        "  workflow_dispatch:\n\n"
        "permissions:\n"
        "  contents: read\n"
        "  pull-requests: write\n"
        "  security-events: write\n"
        "  id-token: write\n"
        "  packages: write\n\n"
        "jobs:\n"
        "  orchestrate:\n"
        f"    uses: {platform_ref}/.github/workflows/reusable-sdlc-orchestrator.yml@main\n"
        "    secrets: inherit\n"
    )
    return {
        ".github/sdlc-config.yml": sdlc_config,
        ".github/workflows/sdlc-platform.yml": caller_ci,
    }


def sync_repo(row: dict[str, str], platform_ref: str, dry_run: bool) -> None:
    """Clone repo, write minimal SDLC files to a branch, and open a PR."""
    slug = f"{row['owner']}/{row['repo']}"
    files = build_downstream_config(row, platform_ref)
    if dry_run:
        print(f"[DRY-RUN] Would open onboarding PR on {slug} with {list(files.keys())}")
        return

    branch = "chore/sdlc-platform-onboarding"
    with tempfile.TemporaryDirectory() as tmp:
        repo_dir = Path(tmp) / row["repo"]
        subprocess.run(["gh", "repo", "clone", slug, str(repo_dir)], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "checkout", "-B", branch], check=True)
        for rel, content in files.items():
            target = repo_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
        status = subprocess.run(
            ["git", "-C", str(repo_dir), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        )
        if not status.stdout.strip():
            print(f"[SKIP] {slug} already up to date.")
            return
        subprocess.run(
            ["git", "-C", str(repo_dir), "commit", "-m", "chore(sdlc): onboard central SDLC platform"],
            check=True,
        )
        subprocess.run(["git", "-C", str(repo_dir), "push", "-u", "origin", branch], check=True)
        subprocess.run(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                slug,
                "--head",
                branch,
                "--base",
                row["default_branch"] or "main",
                "--title",
                "chore(sdlc): onboard central SDLC agentic platform",
                "--body",
                "Adds minimal `.github/sdlc-config.yml` and reusable caller workflow.",
            ],
            check=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Roll out SDLC platform files from repos.csv.")
    parser.add_argument("--csv", type=Path, default=Path(__file__).with_name("repos.csv"))
    parser.add_argument("--platform-repo", default="Adithya-Meda/sdlc-central-hub")
    parser.add_argument("--pilot-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    rows = load_and_validate_inventory(args.csv)
    for row in rows:
        if args.pilot_only and row["pilot"].lower() != "true":
            continue
        sync_repo(row, args.platform_repo, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
