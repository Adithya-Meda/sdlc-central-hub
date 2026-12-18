"""Copilot AI-powered build-time guardrails and syntax/security checks for SDLC agents."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai_check_runner import run_copilot_json_check


def evaluate_write_hook(
    rel_path: str,
    content: str,
    repo_root: Path,
    resolved_cfg: dict[str, Any],
    *,
    task_mode: str = "feature",
    allow_test_edits: bool = True,
) -> dict[str, str]:
    """Use GitHub Copilot AI to allow or block an agent file write against SDLC guardrails."""
    root_resolved = repo_root.resolve()
    clean_rel = rel_path.replace("\\", "/").strip()
    target = (root_resolved / clean_rel).resolve()
    ts = datetime.now(timezone.utc).isoformat()
    guard = resolved_cfg.get("guardrails", {})

    verdict = run_copilot_json_check(
        check_name="build-write-guard",
        instructions=(
            "Return JSON: {\"decision\": \"ALLOW\" | \"BLOCK\", \"hook\": \"<rule-id>\", \"reason\": \"<short reason>\"}.\n"
            "BLOCK if any of the following hold:\n"
            "1. Path traverses outside repository root (`path-boundary`).\n"
            "2. Path falls inside `protected_paths` (`protected-paths`).\n"
            "3. `task_mode` is `bugfix` or `heal`, `allow_test_edits` is false, `target_exists` is true, and the file is a test file (`test-tamper-lock`).\n"
            "4. Content contains hardcoded credentials, AWS/GitHub tokens, or private keys (`secret-guard`).\n"
            "5. Content contains destructive SQL/shell commands such as DROP TABLE/DATABASE, TRUNCATE TABLE, or rm -rf / (`destructive-pattern`).\n"
            "6. File is a Dockerfile violating `blocked_dockerfile_regexes` or using :latest, root user, remote ADD, curl|sh, or ENV/ARG secrets (`dockerfile-policy`).\n"
            "Otherwise return decision=ALLOW, hook=pre-write-guard."
        ),
        payload={
            "rel_path": clean_rel,
            "target_within_repo": root_resolved in target.parents or target == root_resolved,
            "target_exists": target.exists(),
            "task_mode": task_mode,
            "allow_test_edits": allow_test_edits,
            "protected_paths": guard.get("protected_paths", []),
            "blocked_destructive_patterns": guard.get("blocked_destructive_patterns", []),
            "blocked_dockerfile_regexes": guard.get("blocked_dockerfile_regexes", []),
            "content": content[:12000],
        },
        required_keys=("decision", "hook", "reason"),
        repo_root=root_resolved,
    )
    decision = str(verdict["decision"]).strip().upper()
    if decision not in {"ALLOW", "BLOCK"}:
        raise ValueError(f"Invalid AI write hook decision: {decision!r}")
    return {
        "timestamp": ts,
        "hook": str(verdict["hook"]).strip(),
        "decision": decision,
        "path": clean_rel,
        "reason": str(verdict["reason"]).strip(),
    }


def run_post_write_syntax_hook(target_path: Path) -> dict[str, str]:
    """Use GitHub Copilot AI to inspect written file syntax and structural validity."""
    ts = datetime.now(timezone.utc).isoformat()
    content = target_path.read_text(encoding="utf-8", errors="replace") if target_path.is_file() else ""
    verdict = run_copilot_json_check(
        check_name="post-write-syntax",
        instructions=(
            "Return JSON: {\"decision\": \"ALLOW\" | \"BLOCK\", \"reason\": \"<short reason>\"}.\n"
            "Inspect the file content for syntax errors in its language/format (JSON, YAML, Python, JS/TS, Dockerfile, HTML, CSS). "
            "Return BLOCK if invalid syntax is present; otherwise ALLOW."
        ),
        payload={
            "filename": target_path.name,
            "suffix": target_path.suffix.lower(),
            "content": content[:12000],
        },
        required_keys=("decision", "reason"),
        repo_root=target_path.parent,
    )
    decision = str(verdict["decision"]).strip().upper()
    if decision not in {"ALLOW", "BLOCK"}:
        raise ValueError(f"Invalid AI syntax hook decision: {decision!r}")
    return {
        "timestamp": ts,
        "hook": "post-write-syntax",
        "decision": decision,
        "path": target_path.name,
        "reason": str(verdict["reason"]).strip(),
    }


def record_hook_events(events: list[dict[str, Any]], log_path: Path | None = None) -> None:
    """Append hook telemetry decisions as JSONL when logging is enabled."""
    raw_log = os.environ.get("SDLC_HOOK_LOG", "").strip()
    if log_path is None and not raw_log:
        return
    target = log_path or Path(raw_log)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


def check_staged_git_files(
    repo_root: Path,
    policy_path: Path,
    *,
    task_mode: str = "feature",
    allow_test_edits: bool = True,
) -> tuple[bool, list[dict[str, str]]]:
    """Run Copilot AI build hooks across git-staged files."""
    from load_config import load_and_clamp_config

    resolved_cfg = load_and_clamp_config(repo_root, policy_path)
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        capture_output=True,
        text=True,
        check=False,
    )
    staged = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    events: list[dict[str, str]] = []
    all_ok = True

    for rel in staged:
        target = repo_root / rel
        if not target.is_file():
            continue
        content = target.read_text(encoding="utf-8", errors="replace")
        ev = evaluate_write_hook(
            rel,
            content,
            repo_root,
            resolved_cfg,
            task_mode=task_mode,
            allow_test_edits=allow_test_edits,
        )
        events.append(ev)
        if ev["decision"] != "ALLOW":
            all_ok = False
            continue
        syntax_ev = run_post_write_syntax_hook(target)
        events.append(syntax_ev)
        if syntax_ev["decision"] != "ALLOW":
            all_ok = False

    record_hook_events(events)
    return all_ok, events


def main() -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Run Copilot AI SDLC build-time hooks.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument(
        "--policy-path",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "policy" / "central-policy.yml",
    )
    parser.add_argument("--staged", action="store_true", help="Check git-staged files")
    parser.add_argument("--task-mode", default=os.environ.get("SDLC_TASK_MODE", "feature"))
    parser.add_argument("--lock-tests", action="store_true")
    args = parser.parse_args()

    if args.staged:
        ok, events = check_staged_git_files(
            args.repo_root.resolve(),
            args.policy_path.resolve(),
            task_mode=args.task_mode,
            allow_test_edits=not args.lock_tests,
        )
        for ev in events:
            if ev["decision"] != "ALLOW":
                print(f"[{ev['hook']}] BLOCK {ev['path']}: {ev['reason']}", file=sys.stderr)
        if ok:
            print(f"Copilot AI build hooks passed ({len(events)} checks).")
        return 0 if ok else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
