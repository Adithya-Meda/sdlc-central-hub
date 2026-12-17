"""Deterministic build-time guardrails and verification hooks for AI SDLC agents."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__)(?:/|$)|\.(?:test|spec)\.[A-Za-z0-9]+$|(?:^|/)test_[^/]+\.py$",
    re.IGNORECASE,
)


def is_path_protected(rel_path: str, protected_prefixes: list[str]) -> bool:
    """Check whether a relative path falls inside any central/repo protected path."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    for prefix in protected_prefixes:
        clean_prefix = prefix.replace("\\", "/").lstrip("./")
        if clean_prefix.endswith("*") and norm.startswith(clean_prefix[:-1]):
            return True
        if norm == clean_prefix.rstrip("/") or norm.startswith(clean_prefix):
            return True
    return False

SECRET_LEAK_REGEXES = [
    ("AWS Access Key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}\b")),
    ("Private Key Header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
]


def is_test_file(rel_path: str) -> bool:
    """Return True if path refers to an automated test file."""
    return bool(TEST_PATH_RE.search(rel_path.replace("\\", "/").lstrip("./")))


def has_destructive_pattern(content: str, patterns: list[str]) -> str | None:
    """Detect forbidden destructive SQL or shell snippets."""
    upper = content.upper()
    for pat in patterns:
        if pat.upper() in upper:
            return pat
    return None


def has_blocked_dockerfile_pattern(
    rel_path: str, content: str, regexes: list[str]
) -> str | None:
    """Enforce strict Dockerfile security patterns (pinned digest, non-root, no hardcoded secrets)."""
    filename = Path(rel_path).name.lower()
    if filename != "dockerfile" and not filename.endswith(".dockerfile"):
        return None
    for raw_re in regexes:
        if re.search(raw_re, content):
            return raw_re
    return None


def scan_secret_leaks(content: str) -> str | None:
    """Detect common hardcoded secret/credential patterns."""
    for label, pattern in SECRET_LEAK_REGEXES:
        if pattern.search(content):
            return label
    return None


def evaluate_write_hook(
    rel_path: str,
    content: str,
    repo_root: Path,
    resolved_cfg: dict[str, Any],
    *,
    task_mode: str = "feature",
    allow_test_edits: bool = True,
) -> dict[str, str]:
    """Deterministically allow or block an agent file write against central guardrails."""
    root_resolved = repo_root.resolve()
    clean_rel = rel_path.replace("\\", "/").strip()
    target = (root_resolved / clean_rel).resolve()
    ts = datetime.now(timezone.utc).isoformat()

    def _result(decision: str, hook: str, reason: str) -> dict[str, str]:
        return {
            "timestamp": ts,
            "hook": hook,
            "decision": decision,
            "path": clean_rel,
            "reason": reason,
        }

    if root_resolved not in target.parents and target != root_resolved:
        return _result("BLOCK", "path-boundary", "path traversal outside repository rejected")

    guard = resolved_cfg.get("guardrails", {})
    protected = guard.get("protected_paths", [])
    if is_path_protected(clean_rel, protected):
        return _result("BLOCK", "protected-paths", f"protected path blocked: {clean_rel}")

    if (
        task_mode in {"bugfix", "heal"}
        and not allow_test_edits
        and target.exists()
        and is_test_file(clean_rel)
    ):
        return _result(
            "BLOCK",
            "test-tamper-lock",
            "existing test files are locked during bugfix/self-heal tasks",
        )

    leak = scan_secret_leaks(content)
    if leak:
        return _result("BLOCK", "secret-guard", f"blocked potential credential in diff ({leak})")

    bad_pat = has_destructive_pattern(content, guard.get("blocked_destructive_patterns", []))
    if bad_pat:
        return _result("BLOCK", "destructive-pattern", f"contains blocked pattern: {bad_pat}")

    bad_docker = has_blocked_dockerfile_pattern(
        clean_rel, content, guard.get("blocked_dockerfile_regexes", [])
    )
    if bad_docker:
        return _result("BLOCK", "dockerfile-policy", "violates strict Dockerfile policy")

    return _result("ALLOW", "pre-write-guard", "all deterministic checks passed")


def run_post_write_syntax_hook(target_path: Path) -> dict[str, str]:
    """Run lightweight syntax validation immediately after writing a file."""
    ts = datetime.now(timezone.utc).isoformat()
    suffix = target_path.suffix.lower()

    def _res(ok: bool, detail: str) -> dict[str, str]:
        return {
            "timestamp": ts,
            "hook": "post-write-syntax",
            "decision": "ALLOW" if ok else "BLOCK",
            "path": target_path.name,
            "reason": detail,
        }

    try:
        if suffix == ".json":
            json.loads(target_path.read_text(encoding="utf-8"))
            return _res(True, "valid JSON")
        if suffix in {".yml", ".yaml"}:
            yaml.safe_load(target_path.read_text(encoding="utf-8"))
            return _res(True, "valid YAML")
        if suffix == ".py":
            proc = subprocess.run(
                ["python", "-m", "py_compile", str(target_path)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode != 0:
                return _res(False, (proc.stderr or proc.stdout).strip()[:240])
            return _res(True, "valid Python syntax")
        if suffix in {".js", ".mjs", ".cjs"}:
            node_bin = subprocess.run(
                ["node", "--check", str(target_path)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if node_bin.returncode != 0:
                return _res(False, (node_bin.stderr or node_bin.stdout).strip()[:240])
            return _res(True, "valid JavaScript syntax")
    except (OSError, ValueError, yaml.YAMLError, subprocess.SubprocessError) as exc:
        return _res(False, str(exc)[:240])

    return _res(True, "no syntax checker needed")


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
    """Run deterministic build hooks across git-staged files (local pre-commit / worktree gate)."""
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

    parser = argparse.ArgumentParser(description="Run deterministic SDLC build-time hooks.")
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
            print(f"Build hooks passed ({len(events)} checks).")
        return 0 if ok else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
