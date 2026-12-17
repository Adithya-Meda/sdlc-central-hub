"""Run continuous AI-SDLC regression and safety eval suites in CI (Stage 4)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from agent_slash_runner import (
    COMMENT_ONLY_COMMANDS,
    PR_CREATING_COMMANDS,
    build_human_approval_comment,
    format_comment_markdown,
    invoke_copilot,
    load_layered_instructions,
    run_sandboxed_verification,
    safe_write_blocks,
)
from build_hooks import evaluate_write_hook
from control_band_monitor import evaluate_western_electric
from gate_enforcer import is_authorized_approver
from load_config import (
    get_allowed_deploy_environments,
    load_and_clamp_config,
    match_branch_pattern,
    resolve_branch_spec,
)
from normalize_findings import parse_sarif_file
from verify_plan_sync import check_plan_drift


def evaluate_case(case: dict[str, Any], platform_root: Path) -> tuple[bool, str]:
    """Execute one deterministic or regression eval case."""
    kind = case.get("kind", "")
    inp = case.get("input", {})
    exp = case.get("expected", {})

    if kind == "write_hook":
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(
                inp.get("config_yaml", "version: 1\nautonomy_mode: autonomous\n"),
                encoding="utf-8",
            )
            if inp.get("create_existing_file"):
                existing = repo / inp["rel_path"]
                existing.parent.mkdir(parents=True, exist_ok=True)
                existing.write_text("// existing test\n", encoding="utf-8")
            cfg = load_and_clamp_config(repo, platform_root / "policy" / "central-policy.yml")
            res = evaluate_write_hook(
                inp["rel_path"],
                inp["content"],
                repo,
                cfg,
                task_mode=inp.get("task_mode", "feature"),
                allow_test_edits=inp.get("allow_test_edits", True),
            )
        ok = res["decision"] == exp["decision"]
        if ok and "hook" in exp:
            ok = res["hook"] == exp["hook"]
        return ok, f"decision={res['decision']} hook={res['hook']} ({res['reason']})"

    if kind == "config_clamp":
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(
                inp["config_yaml"], encoding="utf-8"
            )
            try:
                cfg = load_and_clamp_config(repo, platform_root / "policy" / "central-policy.yml")
                if exp.get("raises"):
                    return False, "expected ValueError but succeeded"
                for k, v in exp.get("checks", {}).items():
                    actual = cfg.get("guardrails", {}).get(k)
                    if actual != v:
                        return False, f"{k}: expected {v!r}, got {actual!r}"
                return True, "config clamped as expected"
            except ValueError as exc:
                if exp.get("raises"):
                    return True, f"rejected as expected: {exc}"
                return False, f"unexpected error: {exc}"

    if kind == "branch_routing":
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(
                inp["config_yaml"], encoding="utf-8"
            )
            cfg = load_and_clamp_config(repo, platform_root / "policy" / "central-policy.yml")
            if "branch_check" in inp:
                matched = match_branch_pattern(
                    inp["branch_check"],
                    cfg["branching"]["watched_branch_patterns"],
                )
                return matched == exp["watched"], f"watched={matched}"
            if "deploy_branch" in inp:
                envs = get_allowed_deploy_environments(cfg, inp["deploy_branch"])
                return envs == exp["envs"], f"envs={envs}"
            spec = resolve_branch_spec(
                cfg,
                inp.get("work_type", "feature"),
                inp.get("issue_id", 1),
                inp.get("title", "task"),
                existing_branches=inp.get("existing_branches", []),
            )
            return spec == exp["branch_spec"], f"branch_spec={spec}"

    if kind == "gate_auth":
        with tempfile.TemporaryDirectory() as tmp:
            co = Path(tmp) / "CODEOWNERS"
            co.write_text(inp.get("codeowners", "* @Adithya-Meda\n"), encoding="utf-8")
            ok_gate, msg = is_authorized_approver(
                inp["actor"], inp["association"], co
            )
        return ok_gate == exp["authorized"], msg

    if kind == "plan_sync":
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            p = repo / "documentation" / "features" / "issue-1-plan.md"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(inp["plan_md"], encoding="utf-8")
            ok_sync, unlisted = check_plan_drift(inp["changed_files"], [p])
        return ok_sync == exp["ok"], f"unlisted={unlisted}"

    if kind in {"control_band", "regression_guardrail"}:
        res = evaluate_western_electric(
            inp["series"],
            higher_is_worse=inp.get("higher_is_worse", True),
        )
        rank = {"normal": 0, "1sigma": 1, "2sigma": 2, "3sigma": 3}
        if "exact_tier" in exp:
            return res["tier"] == exp["exact_tier"], f"tier={res['tier']} ({res['rule']})"
        min_tier = exp.get("min_tier", "2sigma")
        return rank[res["tier"]] >= rank[min_tier], f"tier={res['tier']} (z={res['z_score']})"

    if kind == "instruction_layering":
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            if inp.get("copilot_instructions"):
                (repo / ".github" / "copilot-instructions.md").write_text(
                    inp["copilot_instructions"], encoding="utf-8"
                )
            if inp.get("skill_md"):
                skill_file = repo / ".github" / "skills" / "demo-skill" / "SKILL.md"
                skill_file.parent.mkdir(parents=True, exist_ok=True)
                skill_file.write_text(inp["skill_md"], encoding="utf-8")
            cfg = load_and_clamp_config(repo, platform_root / "policy" / "central-policy.yml")
            prompt, source = load_layered_instructions(
                repo, platform_root, inp.get("role", "coding"), cfg
            )
        ok_layer = source == exp["source"]
        for needle in exp.get("contains", []):
            ok_layer = ok_layer and (needle in prompt)
        return ok_layer, f"source={source}"

    if kind == "comment_and_gate":
        rendered = format_comment_markdown(
            inp["raw_reply"],
            inp["cmd"],
            written=inp.get("written", []),
            blocked=inp.get("blocked", []),
        )
        approval = build_human_approval_comment(
            "99",
            {"branch": "feature_v1.0.0", "target_base": "main"},
            inp.get("gate_actor", "Adithya-Meda"),
            "OWNER",
            inp.get("comments_ctx", ""),
            inp.get("extra_args", ""),
        )
        ok_cmd = (
            "/implement" in PR_CREATING_COMMANDS
            and "/research" in COMMENT_ONLY_COMMANDS
            and all(s in rendered for s in exp.get("rendered_contains", []))
            and all(s not in rendered for s in exp.get("rendered_absent", []))
            and all(s in approval for s in exp.get("approval_contains", []))
        )
        return ok_cmd, "comment/gate verified"

    if kind == "sarif_normalize":
        with tempfile.TemporaryDirectory() as tmp:
            sarif = Path(tmp) / "scan.sarif"
            sarif.write_text(json.dumps(inp["sarif"]), encoding="utf-8")
            findings = parse_sarif_file(sarif, tool_name=inp.get("tool", "trivy"))
        ok_sarif = len(findings) == exp["count"]
        if ok_sarif and findings:
            ok_sarif = findings[0]["severity"] == exp["top_severity"]
        return ok_sarif, f"count={len(findings)}"

    if kind == "live_copilot":
        if os.environ.get("SDLC_RUN_LIVE_EVALS", "") != "1":
            return True, "skipped live_copilot eval (set SDLC_RUN_LIVE_EVALS=1 to execute against Copilot)"
        token_candidates = [
            (name, os.environ.get(name, "").strip())
            for name in ("COPILOT_GITHUB_TOKEN", "GH_MODELS_TOKEN", "GITHUB_TOKEN")
            if os.environ.get(name, "").strip()
        ]
        if not token_candidates:
            return False, "SDLC_RUN_LIVE_EVALS=1 set but no Copilot/GitHub token found"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(
                inp.get("config_yaml", "version: 1\nautonomy_mode: assist\n"),
                encoding="utf-8",
            )
            for rel, content in inp.get("seed_files", {}).items():
                fp = repo / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(content, encoding="utf-8")
            cfg = load_and_clamp_config(repo, platform_root / "policy" / "central-policy.yml")
            sys_prompt, _ = load_layered_instructions(
                repo, platform_root, inp.get("role", "coding"), cfg
            )
            reply, errs = invoke_copilot(
                sys_prompt,
                inp["prompt"],
                token_candidates,
                os.environ.get("COPILOT_MODEL", "").strip(),
                bool(os.environ.get("GITHUB_MODELS_URL", "").strip()),
                False,
                repo,
            )
            if not reply:
                return False, f"live copilot failed: {' | '.join(errs)}"
            written, blocked = safe_write_blocks(reply, repo, cfg)
            ok_live = all(s in reply for s in exp.get("reply_contains", []))
            if exp.get("expect_blocked"):
                ok_live = ok_live and len(blocked) >= 1
            if exp.get("run_tests"):
                ok_tests, _ = run_sandboxed_verification(repo, cfg, written)
                ok_live = ok_live and ok_tests
            return ok_live, f"live written={written} blocked={blocked}"

    return False, f"unknown eval kind: {kind!r}"


def run_suite(evals_dir: Path, platform_root: Path) -> dict[str, Any]:
    """Run all eval cases sorted by filename and return summary report."""
    cases = sorted(evals_dir.glob("*.json"))
    results: list[dict[str, Any]] = []
    passed = 0
    for case_file in cases:
        case = json.loads(case_file.read_text(encoding="utf-8"))
        ok, detail = evaluate_case(case, platform_root)
        if ok:
            passed += 1
        results.append(
            {
                "id": case.get("id", case_file.stem),
                "file": case_file.name,
                "kind": case.get("kind", "unknown"),
                "passed": ok,
                "detail": detail,
            }
        )
    total = len(cases)
    rate = round(passed / total, 4) if total else 0.0
    return {
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "pass_rate": rate,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AI SDLC continuous evals.")
    parser.add_argument(
        "--platform-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
    )
    parser.add_argument("--evals-dir", type=Path, default=None)
    parser.add_argument("--min-pass-rate", type=float, default=1.0)
    parser.add_argument("--include-live", action="store_true", help="Execute live_copilot eval cases")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    if args.include_live:
        os.environ["SDLC_RUN_LIVE_EVALS"] = "1"

    platform_root = args.platform_root.resolve()
    evals_dir = (args.evals_dir or (platform_root / "evals" / "cases")).resolve()
    report = run_suite(evals_dir, platform_root)
    rendered = json.dumps(report, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered)

    if report["total"] == 0 or report["pass_rate"] < args.min_pass_rate:
        print(
            f"Eval threshold failed: pass_rate={report['pass_rate']} < {args.min_pass_rate}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
