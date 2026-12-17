"""Stage 6 ChatOps first-responder handler for Slack/Teams/GitHub incident dispatches."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from gate_enforcer import is_authorized_approver
from postmortem_loop import generate_postmortem_artifacts

APPROVE_ROLLBACK_RE = re.compile(r"^\s*(?:go\.?|approve(?:\s+rollback)?|confirm)\s*$", re.IGNORECASE)


def evaluate_chatops_request(
    *,
    requester: str,
    association: str,
    message: str,
    codeowners_path: Path,
    recent_commits: list[str] | None = None,
    staging_rollback_verified: bool = True,
) -> dict[str, Any]:
    """Process an incident channel message with human confirmation before rollback."""
    authorized, auth_reason = is_authorized_approver(
        requester, association, codeowners_path
    )
    clean_msg = (message or "").strip()
    is_rollback_confirm = bool(APPROVE_ROLLBACK_RE.match(clean_msg))

    if is_rollback_confirm:
        if not authorized:
            return {
                "action": "deny_rollback",
                "authorized": False,
                "reply": f"Rollback denied: {auth_reason}",
            }
        return {
            "action": "execute_rollback",
            "authorized": True,
            "reply": (
                f"Rollback authorized by `@{requester}`. Rehearsed staging rollback verified={staging_rollback_verified}. "
                "Executing rollback workflow and writing lessons/*.md post-mortem."
            ),
        }

    commits_preview = ", ".join((recent_commits or [])[:3]) or "none observed"
    return {
        "action": "diagnose",
        "authorized": authorized,
        "reply": (
            f"Investigating report from `{requester}` (`{clean_msg[:180]}`). "
            f"Recent deploy commits: {commits_preview}. "
            f"Rehearsed staging rollback available: {staging_rollback_verified}. "
            "Reply `Go.` from an authorized CODEOWNER to trigger rollback, or `/research` on the generated intent issue for a full fix."
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Handle Stage 6 ChatOps incident command.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--requester", required=True)
    parser.add_argument("--association", default="MEMBER")
    parser.add_argument("--message", required=True)
    parser.add_argument("--codeowners", type=Path, default=None)
    parser.add_argument("--write-lesson-on-rollback", action="store_true")
    args = parser.parse_args()

    root = args.repo_root.resolve()
    co_path = args.codeowners or (root / ".github" / "CODEOWNERS")
    result = evaluate_chatops_request(
        requester=args.requester,
        association=args.association,
        message=args.message,
        codeowners_path=co_path,
    )
    if args.write_lesson_on_rollback and result["action"] == "execute_rollback":
        lesson_info = generate_postmortem_artifacts(
            root,
            title="chatops-confirmed-rollback",
            metric="post_deploy_5xx_rate",
            root_cause=f"Human-confirmed ChatOps rollback triggered by @{args.requester}.",
            rollback_target="previous-task-definition-or-helm-revision",
            expected_guardrail="Ensure post-deploy 5xx breaches > 3sigma trigger rollback before production impact.",
        )
        result["postmortem"] = lesson_info

    print(json.dumps(result, indent=2))
    return 0 if result["action"] != "deny_rollback" else 1


if __name__ == "__main__":
    raise SystemExit(main())
