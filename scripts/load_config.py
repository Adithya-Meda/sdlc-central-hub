"""Load, validate, and policy-clamp downstream .github/sdlc-config.yml."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

VALID_AUTONOMY_MODES = {"observe_only", "assist", "autonomous"}
VALID_COMMIT_STYLES = {"conventional", "jira_prefix", "freeform"}
VALID_SEVERITIES = {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
SLUG_UNSAFE_RE = re.compile(r"[^a-z0-9-]+")


def _load_yaml_or_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(raw)
    else:
        data = yaml.safe_load(raw) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping in {path}, got {type(data).__name__}")
    return data


def _detect_default_branch(explicit: str | None) -> str:
    if explicit and explicit != "auto":
        return explicit
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if event_path and Path(event_path).is_file():
        try:
            payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
            branch = payload.get("repository", {}).get("default_branch")
            if isinstance(branch, str) and branch.strip():
                return branch.strip()
        except (OSError, json.JSONDecodeError):
            pass
    ref_name = os.environ.get("GITHUB_BASE_REF") or os.environ.get("DEFAULT_BRANCH")
    if ref_name and ref_name.strip():
        return ref_name.strip()
    return "main"


def _legacy_fallback(repo_root: Path) -> dict[str, Any]:
    """Support repos still using legacy .github/scripts/config.json."""
    legacy_path = repo_root / ".github" / "scripts" / "config.json"
    if not legacy_path.is_file():
        return {}
    legacy = _load_yaml_or_json(legacy_path)
    return {
        "version": 1,
        "autonomy_mode": "assist",
        "ai_engine": "copilot",
        "branching": {
            "strategy": "github_flow",
            "default_branch": "auto",
            "commit_style": "conventional",
            "fallback_rule": "feature",
            "rules": {
                "feature": {"branch": "agent/issue-{id}", "target_base": "auto"}
            },
        },
        "build": {
            "stack": legacy.get("repository", {}).get("stack", "generic"),
        },
        "security_and_quality": {
            "managed_tools": [],
            "watch_workflows": ["*"],
            "fail_on_severity": "HIGH",
        },
    }


def _slugify(text: str, max_len: int = 36) -> str:
    cleaned = SLUG_UNSAFE_RE.sub("-", text.lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    return (cleaned[:max_len].rstrip("-")) or "task"


def match_branch_pattern(branch_name: str, patterns: list[str] | None) -> bool:
    """Match a branch name against glob patterns (*, **, ?) and optional !negations."""
    if not patterns:
        return True
    clean_branch = branch_name.strip()
    if not clean_branch:
        return False

    positives = [p.strip() for p in patterns if p.strip() and not p.strip().startswith("!")]
    negatives = [p.strip()[1:] for p in patterns if p.strip().startswith("!") and len(p.strip()) > 1]

    def _matches(pat: str) -> bool:
        if pat == "**":
            return True
        if pat.endswith("/**"):
            prefix = pat[:-3]
            return clean_branch == prefix or clean_branch.startswith(prefix + "/")
        if "**" in pat:
            regex = "^" + re.escape(pat).replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", ".") + "$"
            return re.match(regex, clean_branch) is not None
        return fnmatch.fnmatchcase(clean_branch, pat)

    matched = True if not positives else any(_matches(p) for p in positives)
    if not matched:
        return False
    return not any(_matches(n) for n in negatives)


def get_allowed_deploy_environments(config: dict[str, Any], branch_name: str) -> list[str]:
    """Return environment names whose branch_patterns match branch_name."""
    envs = config.get("deployment", {}).get("environments", [])
    if not envs:
        return ["staging", "production"]
    allowed: list[str] = []
    for env in envs:
        name = env.get("name")
        if name and match_branch_pattern(branch_name, env.get("branch_patterns")):
            allowed.append(str(name))
    return allowed


def _next_sequence_value(
    template: str,
    placeholder: str,
    existing_branches: list[str],
    start_at: int = 0,
) -> int:
    """Compute the next sequential integer for {next_patch} or {next_seq}."""
    escaped = re.escape(template)
    marker = re.escape(placeholder)
    pattern = "^" + escaped.replace(marker, r"(\d+)") + "$"
    regex = re.compile(pattern)
    found: list[int] = []
    for branch in existing_branches:
        match = regex.match(branch.strip())
        if match:
            found.append(int(match.group(1)))
    return (max(found) + 1) if found else start_at


def resolve_branch_spec(
    config: dict[str, Any],
    work_type: str,
    issue_id: str | int,
    title: str = "task",
    existing_branches: list[str] | None = None,
) -> dict[str, str]:
    """Resolve branch name and target base from configured branching rules."""
    branching = config["branching"]
    rules = branching.get("rules", {})
    fallback_key = branching.get("fallback_rule", "feature")
    rule = rules.get(work_type) or rules.get(fallback_key) or {
        "branch": "agent/issue-{id}",
        "target_base": "auto",
    }
    slug = _slugify(title)
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "", str(issue_id)) or "0"
    branch_name = (
        rule["branch"]
        .replace("{id}", safe_id)
        .replace("{issue_id}", safe_id)
        .replace("{slug}", slug)
    )
    branches = existing_branches or []
    if "{next_patch}" in branch_name:
        next_patch = _next_sequence_value(branch_name, "{next_patch}", branches, start_at=0)
        branch_name = branch_name.replace("{next_patch}", str(next_patch))
    if "{next_seq}" in branch_name:
        next_seq = _next_sequence_value(branch_name, "{next_seq}", branches, start_at=1)
        branch_name = branch_name.replace("{next_seq}", str(next_seq))

    target_base = rule["target_base"]
    if target_base == "auto":
        target_base = branching["resolved_default_branch"]
    return {"branch": branch_name, "target_base": target_base}


def resolve_promotion_target(
    config: dict[str, Any],
    current_branch: str,
) -> dict[str, Any] | None:
    """Find the next upstream promotion PR target for a branch in promotion_chain."""
    chain = config.get("branching", {}).get("promotion_chain", [])
    default_branch = config.get("branching", {}).get("resolved_default_branch", "main")
    for hop in chain:
        src_pat = str(hop.get("branch", "")).strip()
        if src_pat and match_branch_pattern(current_branch, [src_pat]):
            next_target = str(hop.get("next_target", "")).strip()
            if next_target == "auto":
                next_target = default_branch
            if next_target and next_target != current_branch:
                return {
                    "source_branch": current_branch,
                    "target_branch": next_target,
                    "auto_open_pr": bool(hop.get("auto_open_pr", True)),
                }
    return None


def load_and_clamp_config(
    repo_root: Path,
    policy_path: Path,
) -> dict[str, Any]:
    """Merge downstream sdlc-config.yml with central-policy.yml ceilings."""
    policy = _load_yaml_or_json(policy_path)
    config_path = repo_root / ".github" / "sdlc-config.yml"
    if config_path.is_file():
        user_cfg = _load_yaml_or_json(config_path)
    else:
        user_cfg = _legacy_fallback(repo_root)

    ai_policy = policy.get("ai", {})
    guard_policy = policy.get("guardrails", {})

    autonomy_mode = user_cfg.get("autonomy_mode", "observe_only")
    if autonomy_mode not in VALID_AUTONOMY_MODES:
        raise ValueError(f"Invalid autonomy_mode: {autonomy_mode!r}")

    allowed_engines = set(ai_policy.get("allowed_engines", ["copilot"]))
    requested_engine = user_cfg.get("ai_engine", ai_policy.get("default_engine", "copilot"))
    if requested_engine not in allowed_engines:
        raise ValueError(
            f"ai_engine {requested_engine!r} violates central policy; allowed: {sorted(allowed_engines)}"
        )

    branching_in = user_cfg.get("branching", {})
    default_branch = _detect_default_branch(branching_in.get("default_branch", "auto"))
    commit_style = branching_in.get("commit_style", "conventional")
    if commit_style not in VALID_COMMIT_STYLES:
        raise ValueError(f"Invalid commit_style: {commit_style!r}")

    default_rules = {
        "feature": {"branch": "agent/issue-{id}", "target_base": "auto"},
        "bugfix": {"branch": "fix/issue-{id}-{slug}", "target_base": "auto"},
        "hotfix": {"branch": "hotfix/issue-{id}-{slug}", "target_base": "auto"},
    }
    rules = branching_in.get("rules") or default_rules

    guard_in = user_cfg.get("guardrails", {})
    ceiling = int(guard_policy.get("max_heal_attempts_ceiling", 3))
    requested_attempts = int(guard_in.get("max_heal_attempts", 2))
    clamped_attempts = max(0, min(requested_attempts, ceiling))

    central_protected = list(guard_policy.get("protected_paths", []))
    repo_protected = list(guard_in.get("protected_paths", []))
    merged_protected = list(dict.fromkeys(central_protected + repo_protected))

    sec_in = user_cfg.get("security_and_quality", {})
    fail_severity = str(sec_in.get("fail_on_severity", "HIGH")).upper()
    if fail_severity not in VALID_SEVERITIES:
        raise ValueError(f"Invalid fail_on_severity: {fail_severity!r}")

    ghas_in = user_cfg.get("ghas", {})
    ghas_cfg = {
        "enabled": bool(ghas_in.get("enabled", False)),
        "auto_triage_dependabot": bool(ghas_in.get("auto_triage_dependabot", True)),
        "auto_heal_dependabot_prs": bool(ghas_in.get("auto_heal_dependabot_prs", False)),
        "auto_fix_code_scanning": bool(ghas_in.get("auto_fix_code_scanning", False)),
        # Central policy strictly enforces escalate_only for leaked secrets
        "secret_scanning_action": guard_policy.get("secret_scanning_action", "escalate_only"),
    }

    deploy_in = user_cfg.get("deployment", {})
    build_in = user_cfg.get("build", {})

    return {
        "version": int(user_cfg.get("version", 1)),
        "autonomy_mode": autonomy_mode,
        "ai_engine": requested_engine,
        "runners": user_cfg.get("runners", {"default": "ubuntu-latest"}),
        "branching": {
            "strategy": branching_in.get("strategy", "github_flow"),
            "default_branch": branching_in.get("default_branch", "auto"),
            "resolved_default_branch": default_branch,
            "commit_style": commit_style,
            "fallback_rule": branching_in.get("fallback_rule", "feature"),
            "watched_branch_patterns": list(branching_in.get("watched_branch_patterns", ["**"])),
            "promotion_chain": list(branching_in.get("promotion_chain", [])),
            "rules": rules,
        },
        "build": build_in,
        "security_and_quality": {
            "managed_tools": list(sec_in.get("managed_tools", [])),
            "watch_workflows": list(sec_in.get("watch_workflows", ["*"])),
            "fail_on_severity": fail_severity,
        },
        "ghas": ghas_cfg,
        "guardrails": {
            "max_heal_attempts": clamped_attempts,
            "require_plan_approval": bool(guard_in.get("require_plan_approval", True)),
            "kill_switch_label": str(
                guard_in.get("kill_switch_label")
                or guard_policy.get("kill_switch_label", "ai-paused")
            ),
            "protected_paths": merged_protected,
            "blocked_destructive_patterns": list(
                guard_policy.get("blocked_destructive_patterns", [])
            ),
            "blocked_dockerfile_regexes": list(
                guard_policy.get("blocked_dockerfile_regexes", [])
            ),
            "threat_detection_mode": guard_policy.get("threat_detection_mode", "strict"),
            "allow_ruleset_bypass": bool(guard_policy.get("allow_ruleset_bypass", False)),
        },
        "deployment": deploy_in,
    }


def _write_github_output(resolved: dict[str, Any]) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if not out_file:
        return
    sec = resolved["security_and_quality"]
    managed = set(sec["managed_tools"])
    with open(out_file, "a", encoding="utf-8") as fh:
        fh.write(f"config_json={json.dumps(resolved, separators=(',', ':'))}\n")
        fh.write(f"autonomy_mode={resolved['autonomy_mode']}\n")
        fh.write(f"default_branch={resolved['branching']['resolved_default_branch']}\n")
        fh.write(f"managed_tools_json={json.dumps(sorted(managed))}\n")
        fh.write(f"ghas_enabled={str(resolved['ghas']['enabled']).lower()}\n")
        fh.write(f"max_heal_attempts={resolved['guardrails']['max_heal_attempts']}\n")
        fh.write(f"kill_switch_label={resolved['guardrails']['kill_switch_label']}\n")
        fh.write(f"deploy_runtime={resolved['deployment'].get('runtime', 'none')}\n")
        if "branch_watched" in resolved:
            fh.write(f"branch_watched={str(resolved['branch_watched']).lower()}\n")
        if "allowed_deploy_environments" in resolved:
            fh.write(
                f"allowed_deploy_envs_json={json.dumps(resolved['allowed_deploy_environments'])}\n"
            )
        promo = resolved.get("promotion_target")
        fh.write(f"promotion_target_json={json.dumps(promo or {})}\n")
        fh.write(
            f"has_promotion_target={'true' if promo and promo.get('auto_open_pr') else 'false'}\n"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve and policy-clamp SDLC config.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument(
        "--policy-path",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "policy" / "central-policy.yml",
    )
    parser.add_argument("--work-type", default="", help="Optional work type for branch resolution")
    parser.add_argument("--issue-id", default="0", help="Optional issue/ticket ID")
    parser.add_argument("--title", default="task", help="Optional issue title for branch slug")
    parser.add_argument(
        "--existing-branches",
        default="",
        help="Comma- or newline-separated existing remote branches for {next_patch}/{next_seq}",
    )
    parser.add_argument(
        "--branch",
        default=os.environ.get("GITHUB_HEAD_REF") or os.environ.get("GITHUB_REF_NAME") or "",
        help="Optional active branch name to evaluate watched_branch_patterns",
    )
    args = parser.parse_args()

    try:
        resolved = load_and_clamp_config(args.repo_root.resolve(), args.policy_path.resolve())
        if args.work_type:
            existing = [
                b.strip()
                for b in re.split(r"[\r\n,]+", args.existing_branches)
                if b.strip()
            ]
            resolved["resolved_branch"] = resolve_branch_spec(
                resolved,
                args.work_type,
                args.issue_id,
                args.title,
                existing_branches=existing,
            )
        if args.branch:
            resolved["branch_watched"] = match_branch_pattern(
                args.branch, resolved["branching"]["watched_branch_patterns"]
            )
            resolved["allowed_deploy_environments"] = get_allowed_deploy_environments(
                resolved, args.branch
            )
            resolved["promotion_target"] = resolve_promotion_target(resolved, args.branch)
    except (ValueError, OSError, yaml.YAMLError, json.JSONDecodeError) as exc:
        print(f"Configuration validation error: {exc}", file=sys.stderr)
        return 1

    _write_github_output(resolved)
    print(json.dumps(resolved, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
