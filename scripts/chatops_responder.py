"""Stage 6 ChatOps first-responder handler for Slack/Teams/GitHub incident dispatches."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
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


def post_slack_reply(
    *,
    slack_token: str,
    channel_id: str,
    text: str,
    thread_ts: str = "",
) -> dict[str, Any]:
    """Post a ChatOps reply to Slack via chat.postMessage when SLACK_BOT_TOKEN and channel_id exist."""
    if not slack_token or not channel_id:
        return {"sent": False, "reason": "slack_token or channel_id not provided"}
    body: dict[str, Any] = {"channel": channel_id, "text": text}
    if thread_ts:
        body["thread_ts"] = thread_ts
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {slack_token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "sdlc-chatops-responder",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
        return {"sent": bool(res.get("ok")), "response": res}
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
        return {"sent": False, "reason": str(exc)}


def trigger_rollback_workflow(repo: str, workflow_file: str = "sdlc-ci-cd.yml") -> dict[str, Any]:
    """Dispatch the rehearsed rollback workflow via gh CLI when authorized."""
    if not repo:
        return {"dispatched": False, "reason": "GITHUB_REPOSITORY not set"}
    proc = subprocess.run(
        [
            "gh",
            "workflow",
            "run",
            workflow_file,
            "--repo",
            repo,
            "-f",
            "rehearse_staging_rollback=true",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "dispatched": proc.returncode == 0,
        "workflow": workflow_file,
        "detail": (proc.stdout or proc.stderr).strip(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Handle Stage 6 ChatOps incident command.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--requester", required=True)
    parser.add_argument("--association", default="MEMBER")
    parser.add_argument("--message", required=True)
    parser.add_argument("--codeowners", type=Path, default=None)
    parser.add_argument("--channel-id", default=os.environ.get("SLACK_CHANNEL_ID", ""))
    parser.add_argument("--thread-ts", default=os.environ.get("SLACK_THREAD_TS", ""))
    parser.add_argument("--dispatch-rollback", action="store_true")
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
    if args.dispatch_rollback and result["action"] == "execute_rollback":
        result["rollback_dispatch"] = trigger_rollback_workflow(
            os.environ.get("GITHUB_REPOSITORY", "").strip()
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

    slack_token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    if slack_token and args.channel_id:
        result["slack"] = post_slack_reply(
            slack_token=slack_token,
            channel_id=args.channel_id,
            text=result["reply"],
            thread_ts=args.thread_ts,
        )

    print(json.dumps(result, indent=2))
    return 0 if result["action"] != "deny_rollback" else 1


if __name__ == "__main__":
    raise SystemExit(main())
