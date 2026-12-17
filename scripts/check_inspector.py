"""Inspect PR Check Runs and Commit Statuses for brownfield & external CI tools."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

FAILURE_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure"}


def _github_get(url: str, token: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "sdlc-agentic-platform",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def classify_check_name(name: str) -> str:
    """Route a failing check name to the appropriate agent category."""
    lower = name.lower()
    if any(k in lower for k in ("sonar", "trivy", "snyk", "codeql", "checkmarx", "gitleaks", "sec")):
        return "security_quality"
    if any(k in lower for k in ("commit", "title", "dco", "jira", "pr-", "label", "lint-pr")):
        return "pr_metadata"
    if any(k in lower for k in ("test", "build", "maven", "mvn", "npm", "pytest", "docker", "helm")):
        return "build_test"
    return "external_ci"


def inspect_ref(api_url: str, repo: str, ref: str, token: str) -> dict[str, Any]:
    """Return normalized Check Run and Commit Status failures for a commit SHA."""
    checks_data = _github_get(f"{api_url}/repos/{repo}/commits/{ref}/check-runs", token)
    status_data = _github_get(f"{api_url}/repos/{repo}/commits/{ref}/status", token)

    failures: list[dict[str, Any]] = []
    for run in checks_data.get("check_runs", []):
        conclusion = str(run.get("conclusion") or "").lower()
        if conclusion in FAILURE_CONCLUSIONS:
            name = str(run.get("name", "unknown"))
            failures.append(
                {
                    "source": "check_run",
                    "name": name,
                    "category": classify_check_name(name),
                    "conclusion": conclusion,
                    "title": (run.get("output") or {}).get("title") or "",
                    "summary": ((run.get("output") or {}).get("summary") or "")[:500],
                    "details_url": run.get("details_url") or run.get("html_url") or "",
                }
            )

    for st in status_data.get("statuses", []):
        state = str(st.get("state") or "").lower()
        if state in {"failure", "error"}:
            ctx = str(st.get("context", "external-status"))
            failures.append(
                {
                    "source": "commit_status",
                    "name": ctx,
                    "category": classify_check_name(ctx),
                    "conclusion": state,
                    "title": ctx,
                    "summary": str(st.get("description") or "")[:500],
                    "details_url": st.get("target_url") or "",
                }
            )

    return {
        "ref": ref,
        "total_failures": len(failures),
        "failures": failures,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect PR check runs and commit statuses.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("GITHUB_TOKEN is required", file=sys.stderr)
        return 1

    try:
        report = inspect_ref(args.api_url.rstrip("/"), args.repo, args.ref, token)
    except urllib.error.URLError as exc:
        print(f"GitHub API request failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
