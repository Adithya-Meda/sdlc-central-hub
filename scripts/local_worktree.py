"""Create isolated git worktrees and install deterministic pre-commit hooks for parallel Copilot sessions."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def install_pre_commit_hook(repo_root: Path, platform_root: Path) -> Path:
    """Install a git pre-commit hook that invokes build_hooks.py and verify_plan_sync.py."""
    hooks_dir = repo_root / ".git" / "hooks"
    if (repo_root / ".git").is_file():
        # Worktree .git file points to main repo gitdir
        git_dir_proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        )
        hooks_dir = Path(git_dir_proc.stdout.strip()) / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    build_hooks_py = (platform_root / "scripts" / "build_hooks.py").resolve()
    plan_sync_py = (platform_root / "scripts" / "verify_plan_sync.py").resolve()
    policy_yml = (platform_root / "policy" / "central-policy.yml").resolve()

    script = (
        "#!/usr/bin/env sh\n"
        "set -e\n"
        f'PYTHONPATH="{platform_root.resolve() / "scripts"}" python "{build_hooks_py}" '
        f'--repo-root "$(git rev-parse --show-toplevel)" --policy-path "{policy_yml}" --staged\n'
        f'python "{plan_sync_py}" --repo-root "$(git rev-parse --show-toplevel)"\n'
    )
    hook_path.write_text(script, encoding="utf-8")
    hook_path.chmod(0o755)
    return hook_path


def create_parallel_worktree(
    repo_root: Path,
    branch_name: str,
    base_ref: str = "HEAD",
    worktree_dir: Path | None = None,
) -> Path:
    """Create a separate git worktree on its own branch for a parallel Copilot CLI session."""
    safe_slug = branch_name.replace("/", "-")
    target_dir = worktree_dir or (repo_root.parent / f"{repo_root.name}-{safe_slug}")
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "-b", branch_name, str(target_dir), base_ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip())
    return target_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up parallel git worktree and local SDLC hooks.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument(
        "--platform-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
    )
    parser.add_argument("--branch", default="", help="Create parallel worktree for this branch")
    parser.add_argument("--base-ref", default="HEAD")
    parser.add_argument("--install-hooks", action="store_true")
    args = parser.parse_args()

    repo_root = args.repo_root.resolve()
    platform_root = args.platform_root.resolve()

    if args.install_hooks:
        hook_path = install_pre_commit_hook(repo_root, platform_root)
        print(f"Installed pre-commit guardrail hook at {hook_path}")

    if args.branch:
        try:
            wt = create_parallel_worktree(repo_root, args.branch, base_ref=args.base_ref)
        except RuntimeError as exc:
            print(f"Worktree creation failed: {exc}", file=sys.stderr)
            return 1
        print(f"Created worktree at {wt}")
        print(f"Launch parallel Copilot CLI session: cd {wt} && copilot")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
