"""Environment-scoped MCP server exposing SDLC deployment status, staging deploy, and rollback tools."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from gate_enforcer import is_authorized_approver
from load_config import load_and_clamp_config

TOOLS = [
    {
        "name": "deploy_status",
        "description": "Inspect recent SDLC CI/CD workflow runs and deployment status for the repo.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "owner/repo slug"},
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["repo"],
        },
    },
    {
        "name": "deploy_staging",
        "description": "Trigger staging deployment via sdlc-ci-cd.yml (non-production only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "rehearse_rollback": {"type": "boolean", "default": True},
            },
            "required": ["repo"],
        },
    },
    {
        "name": "request_production_approval",
        "description": "Verify CODEOWNERS authorization before triggering production deploy (blocks bots/unauthorized actors).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "actor": {"type": "string"},
                "association": {"type": "string", "default": "OWNER"},
            },
            "required": ["repo", "actor"],
        },
    },
    {
        "name": "rollback_staging",
        "description": "Trigger rehearsed staging rollback or incident triage workflow.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "actor": {"type": "string"},
                "association": {"type": "string", "default": "OWNER"},
            },
            "required": ["repo", "actor"],
        },
    },
]


def execute_mcp_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    repo_root: Path,
    policy_path: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute one policy-gated MCP deployment tool."""
    cfg = load_and_clamp_config(repo_root, policy_path)
    repo = str(arguments.get("repo", "")).strip()
    if not repo:
        return {"ok": False, "error": "repo is required"}

    if name == "deploy_status":
        limit = int(arguments.get("limit", 5))
        if dry_run:
            return {"ok": True, "dry_run": True, "repo": repo, "limit": limit, "runtime": cfg["deployment"]["runtime"]}
        proc = subprocess.run(
            ["gh", "run", "list", "--repo", repo, "--limit", str(limit), "--json", "databaseId,name,status,conclusion,headBranch"],
            capture_output=True,
            text=True,
            check=False,
        )
        return {"ok": proc.returncode == 0, "output": (proc.stdout or proc.stderr).strip()}

    if name == "deploy_staging":
        rehearse = "true" if arguments.get("rehearse_rollback", True) else "false"
        if dry_run:
            return {"ok": True, "dry_run": True, "environment": "staging", "rehearse_rollback": rehearse}
        proc = subprocess.run(
            ["gh", "workflow", "run", "sdlc-ci-cd.yml", "--repo", repo, "-f", "approve_production=false", "-f", f"rehearse_staging_rollback={rehearse}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return {"ok": proc.returncode == 0, "output": (proc.stdout or proc.stderr).strip()}

    if name == "request_production_approval":
        actor = str(arguments.get("actor", ""))
        assoc = str(arguments.get("association", "OWNER"))
        ok_auth, reason = is_authorized_approver(actor, assoc, repo_root / ".github" / "CODEOWNERS", require_explicit_codeowner=True)
        if not ok_auth:
            return {"ok": False, "blocked": True, "reason": reason}
        if dry_run:
            return {"ok": True, "dry_run": True, "environment": "production", "approved_by": actor, "reason": reason}
        proc = subprocess.run(
            ["gh", "workflow", "run", "sdlc-ci-cd.yml", "--repo", repo, "-f", "approve_production=true"],
            capture_output=True,
            text=True,
            check=False,
        )
        return {"ok": proc.returncode == 0, "approved_by": actor, "output": (proc.stdout or proc.stderr).strip()}

    if name == "rollback_staging":
        actor = str(arguments.get("actor", ""))
        assoc = str(arguments.get("association", "OWNER"))
        ok_auth, reason = is_authorized_approver(actor, assoc, repo_root / ".github" / "CODEOWNERS", require_explicit_codeowner=False)
        if not ok_auth:
            return {"ok": False, "blocked": True, "reason": reason}
        if dry_run:
            return {"ok": True, "dry_run": True, "action": "rollback_staging", "authorized_by": actor}
        proc = subprocess.run(
            ["gh", "workflow", "run", "sdlc-ci-cd.yml", "--repo", repo, "-f", "rehearse_staging_rollback=true"],
            capture_output=True,
            text=True,
            check=False,
        )
        return {"ok": proc.returncode == 0, "authorized_by": actor, "output": (proc.stdout or proc.stderr).strip()}

    return {"ok": False, "error": f"unknown tool: {name}"}


def handle_jsonrpc(req: dict[str, Any], *, repo_root: Path, policy_path: Path) -> dict[str, Any] | None:
    """Handle one MCP JSON-RPC 2.0 request over stdio."""
    method = req.get("method", "")
    req_id = req.get("id")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sdlc-deploy-mcp", "version": "1.0.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = req.get("params") or {}
        res = execute_mcp_tool(
            str(params.get("name", "")),
            params.get("arguments") or {},
            repo_root=repo_root,
            policy_path=policy_path,
            dry_run=os.environ.get("SDLC_MCP_DRY_RUN", "") == "1",
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                "isError": not bool(res.get("ok")),
            },
        }
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    repo_root = Path(os.environ.get("SDLC_REPO_ROOT", ".")).resolve()
    policy_path = Path(
        os.environ.get(
            "SDLC_POLICY_PATH",
            str(Path(__file__).resolve().parent.parent / "policy" / "central-policy.yml"),
        )
    ).resolve()
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        req = json.loads(raw)
        resp = handle_jsonrpc(req, repo_root=repo_root, policy_path=policy_path)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
