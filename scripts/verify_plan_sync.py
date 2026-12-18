"""Use GitHub Copilot AI to verify PR diffs remain synchronized with documentation/features/*-plan.md."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from ai_check_runner import run_copilot_json_check


def check_plan_drift(
    changed_files: list[str],
    plan_paths: list[Path],
) -> tuple[bool, list[str]]:
    """Ask Copilot AI whether changed_files align with committed plan.md artifacts."""
    if not plan_paths:
        return True, []

    clean_changed = [f.replace("\\", "/").strip().lstrip("./") for f in changed_files if f.strip()]
    plans_payload = {
        p.as_posix(): p.read_text(encoding="utf-8")[:8000]
        for p in plan_paths
        if p.is_file()
    }
    verdict = run_copilot_json_check(
        check_name="plan-sync-audit",
        instructions=(
            "Return JSON: {\"ok\": true | false, \"unlisted_files\": [\"...\"], \"reason\": \"<short reason>\"}.\n"
            "Verify whether every code/config file in `changed_files` is accounted for in `plans`, OR whether a `*-plan.md` file itself was updated alongside the changes.\n"
            "Files under `documentation/`, `intent/`, `lessons/`, `evals/`, `metrics/`, or `.sdlc-*` do not require listing in plan.md.\n"
            "If unlisted code/config files exist and no plan.md was updated in `changed_files`, set ok=false and list them in `unlisted_files`."
        ),
        payload={
            "changed_files": clean_changed,
            "plans": plans_payload,
        },
        required_keys=("ok", "unlisted_files", "reason"),
    )
    ok = bool(verdict["ok"])
    unlisted = [str(x) for x in (verdict.get("unlisted_files") or [])]
    return ok, unlisted


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify PR diff matches committed plan.md via Copilot AI.")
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
        print("No active plan.md files found; skipping plan synchronization check.")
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
            "Copilot AI plan drift detected (update plan.md in the same commit): "
            + ", ".join(unlisted),
            file=sys.stderr,
        )
        return 1

    print("Copilot AI plan synchronization check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
