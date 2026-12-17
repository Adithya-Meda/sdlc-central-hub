"""Verify that changed files in a PR remain synchronized with documentation/features/*-plan.md."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

PLAN_PATH_RE = re.compile(r"`([A-Za-z0-9_.\-/]+\.[A-Za-z0-9]+)`")
IGNORED_PREFIXES = ("documentation/", "intent/", "lessons/", "evals/", "metrics/")


def extract_planned_files(plan_markdown: str) -> set[str]:
    """Parse backticked file paths listed under the plan document."""
    found: set[str] = set()
    for match in PLAN_PATH_RE.finditer(plan_markdown or ""):
        candidate = match.group(1).strip().lstrip("./")
        if "/" in candidate or candidate.endswith((".js", ".py", ".ts", ".json", ".yml", ".yaml", ".html", ".css")):
            found.add(candidate)
    return found


def check_plan_drift(
    changed_files: list[str],
    plan_paths: list[Path],
) -> tuple[bool, list[str]]:
    """Return (ok, unlisted_files). Always passes if plan itself was updated or no plan files exist."""
    if not plan_paths:
        return True, []

    clean_changed = [f.replace("\\", "/").strip().lstrip("./") for f in changed_files if f.strip()]
    plan_rel_set = {p.as_posix().lstrip("./") for p in plan_paths}

    # If any plan.md was modified alongside the diff, treat plan synchronization as maintained.
    for ch in clean_changed:
        if ch.endswith("-plan.md") or ch in plan_rel_set:
            return True, []

    planned: set[str] = set()
    for p in plan_paths:
        if p.is_file():
            planned |= extract_planned_files(p.read_text(encoding="utf-8"))

    unlisted: list[str] = []
    for ch in clean_changed:
        if ch.startswith(IGNORED_PREFIXES) or ch.startswith(".sdlc-"):
            continue
        if ch not in planned:
            unlisted.append(ch)
    return len(unlisted) == 0, unlisted


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify PR diff matches committed plan.md.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--base-ref", default="origin/main")
    parser.add_argument("--changed-files", nargs="*", default=None)
    args = parser.parse_args()

    root = args.repo_root.resolve()
    plan_paths = sorted(
        p
        for p in (root / "documentation" / "features").glob("*-plan.md")
        if not p.name.startswith("0001-")
    )
    if not plan_paths:
        print("No plan.md files found; skipping plan synchronization check.")
        return 0

    if args.changed_files is not None:
        changed = args.changed_files
    else:
        proc = subprocess.run(
            ["git", "-C", str(root), "diff", "--name-only", f"{args.base_ref}...HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        changed = [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    rel_plans = [p.relative_to(root) for p in plan_paths]
    ok, unlisted = check_plan_drift(changed, [root / rp for rp in rel_plans])
    if not ok:
        print(
            "Plan drift detected: changed files are missing from plan.md (update plan.md in the same commit): "
            + ", ".join(unlisted),
            file=sys.stderr,
        )
        return 1

    print("Plan synchronization check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
