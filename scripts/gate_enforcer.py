"""Copilot AI-powered Manual Approval Gate verification backed by CODEOWNERS and actor context."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from ai_check_runner import run_copilot_json_check


def is_authorized_approver(
    actor: str,
    author_association: str,
    codeowners_path: Path,
    require_explicit_codeowner: bool = False,
) -> tuple[bool, str]:
    """Use GitHub Copilot AI to verify whether an approver is an authorized human maintainer."""
    codeowners_text = (
        codeowners_path.read_text(encoding="utf-8") if codeowners_path.is_file() else ""
    )
    verdict = run_copilot_json_check(
        check_name="gate-enforcer-audit",
        instructions=(
            "Return JSON: {\"authorized\": true | false, \"reason\": \"<short reason>\"}.\n"
            "Rules:\n"
            "1. Reject (`authorized: false`) empty actors, `[bot]` accounts, or `github-actions`.\n"
            "2. Reject unless `author_association` is OWNER, MEMBER, or COLLABORATOR.\n"
            "3. If `require_explicit_codeowner` is true and `codeowners` lists individual `@user` handles, reject if `actor` is not one of those handles.\n"
            "4. Otherwise authorize (`authorized: true`)."
        ),
        payload={
            "actor": actor,
            "author_association": author_association,
            "require_explicit_codeowner": require_explicit_codeowner,
            "codeowners": codeowners_text[:4000],
        },
        required_keys=("authorized", "reason"),
        repo_root=codeowners_path.parent if codeowners_path.parent.exists() else None,
    )
    return bool(verdict["authorized"]), str(verdict["reason"]).strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify manual approval gate authorization via Copilot AI.")
    parser.add_argument("--actor", default=os.environ.get("GATE_ACTOR", ""))
    parser.add_argument(
        "--association",
        default=os.environ.get("GATE_ASSOCIATION", "OWNER"),
    )
    parser.add_argument(
        "--codeowners",
        type=Path,
        default=Path(".github/CODEOWNERS"),
    )
    parser.add_argument("--strict-codeowners", action="store_true")
    args = parser.parse_args()

    allowed, reason = is_authorized_approver(
        args.actor,
        args.association,
        args.codeowners,
        require_explicit_codeowner=args.strict_codeowners,
    )
    print(reason)
    return 0 if allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
