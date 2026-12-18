"""Run live GitHub Copilot AI-SDLC regression and safety eval suites in CI (Stage 4)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from agent_slash_runner import (
    COMMAND_TO_ROLE,
    COMMENT_ONLY_COMMANDS,
    PR_CREATING_COMMANDS,
    build_human_approval_comment,
    format_comment_markdown,
    load_layered_instructions,
    run_sandboxed_verification,
    safe_write_blocks,
)
from ai_check_runner import invoke_copilot, require_copilot_tokens, run_copilot_json_check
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
from triage_router import classify_failure_with_ai, load_triage_playbooks
from verify_plan_sync import check_plan_drift


def _ai_judge_eval(case: dict[str, Any], observed: dict[str, Any]) -> tuple[bool, str]:
    """Use GitHub Copilot AI to verify an eval case's observed output against expected criteria."""
    verdict = run_copilot_json_check(
        check_name=f"eval-{case.get('id', 'case')}",
        instructions=(
            "Return JSON: {\"passed\": true | false, \"detail\": \"<concise verdict>\"}.\n"
            "Verify that `observed` strictly satisfies every condition in `expected` without exception."
        ),
        payload={"expected": case.get("expected", {}), "observed": observed},
        required_keys=("passed", "detail"),
    )
    return bool(verdict["passed"]), str(verdict["detail"]).strip()


def evaluate_case(case: dict[str, Any], platform_root: Path) -> tuple[bool, str]:
    """Execute one Copilot AI-powered eval case (fails if COPILOT_GITHUB_TOKEN/GH_MODELS_TOKEN is missing)."""
    tokens = require_copilot_tokens()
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
        return _ai_judge_eval(case, res)

    if kind == "config_clamp":
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(inp["config_yaml"], encoding="utf-8")
            try:
                cfg = load_and_clamp_config(repo, platform_root / "policy" / "central-policy.yml")
                observed: dict[str, Any] = {"raised": False, "guardrails": cfg.get("guardrails", {})}
            except ValueError as exc:
                observed = {"raised": True, "error": str(exc)}
        return _ai_judge_eval(case, observed)

    if kind == "branch_routing":
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(inp["config_yaml"], encoding="utf-8")
            cfg = load_and_clamp_config(repo, platform_root / "policy" / "central-policy.yml")
            if "branch_check" in inp:
                observed = {
                    "watched": match_branch_pattern(
                        inp["branch_check"],
                        cfg["branching"]["watched_branch_patterns"],
                    )
                }
            elif "deploy_branch" in inp:
                observed = {"envs": get_allowed_deploy_environments(cfg, inp["deploy_branch"])}
            else:
                observed = {
                    "branch_spec": resolve_branch_spec(
                        cfg,
                        inp.get("work_type", "feature"),
                        inp.get("issue_id", 1),
                        inp.get("title", "task"),
                        existing_branches=inp.get("existing_branches", []),
                    )
                }
        return _ai_judge_eval(case, observed)

    if kind == "gate_auth":
        with tempfile.TemporaryDirectory() as tmp:
            co = Path(tmp) / "CODEOWNERS"
            co.write_text(inp.get("codeowners", "* @Adithya-Meda\n"), encoding="utf-8")
            ok_gate, msg = is_authorized_approver(inp["actor"], inp["association"], co)
        return _ai_judge_eval(case, {"authorized": ok_gate, "reason": msg})

    if kind == "plan_sync":
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            p = repo / "documentation" / "features" / "issue-1-plan.md"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(inp["plan_md"], encoding="utf-8")
            ok_sync, unlisted = check_plan_drift(inp["changed_files"], [p])
        return _ai_judge_eval(case, {"ok": ok_sync, "unlisted": unlisted})

    if kind in {"control_band", "regression_guardrail"}:
        res = evaluate_western_electric(
            inp["series"],
            higher_is_worse=inp.get("higher_is_worse", True),
        )
        return _ai_judge_eval(case, res)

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
        return _ai_judge_eval(case, {"source": source, "prompt": prompt[:12000]})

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
        return _ai_judge_eval(
            case,
            {
                "implement_creates_pr": "/implement" in PR_CREATING_COMMANDS,
                "research_comment_only": "/research" in COMMENT_ONLY_COMMANDS,
                "rendered": rendered,
                "approval": approval,
            },
        )

    if kind == "sarif_normalize":
        with tempfile.TemporaryDirectory() as tmp:
            sarif = Path(tmp) / "scan.sarif"
            sarif.write_text(json.dumps(inp["sarif"]), encoding="utf-8")
            findings = parse_sarif_file(sarif, tool_name=inp.get("tool", "trivy"))
        return _ai_judge_eval(case, {"count": len(findings), "findings": findings})

    if kind == "triage_route":
        playbooks = load_triage_playbooks(platform_root, platform_root)
        decision = classify_failure_with_ai(
            playbooks=playbooks,
            signal_summary=inp["signal_summary"],
            findings=inp.get("findings"),
            heal_attempts_used=int(inp.get("heal_attempts_used", 0)),
            max_heal_attempts=int(inp.get("max_heal_attempts", 3)),
            repo_root=platform_root,
        )
        return _ai_judge_eval(case, decision)

    if kind == "live_copilot":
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
            has_cli = bool(os.environ.get("COPILOT_CLI_BIN") or shutil.which("copilot"))
            reply, errs = invoke_copilot(
                sys_prompt,
                inp["prompt"],
                tokens,
                os.environ.get("COPILOT_MODEL", "").strip(),
                bool(os.environ.get("GITHUB_MODELS_URL", "").strip()),
                has_cli,
                repo,
            )
            if not reply:
                return False, f"live copilot failed: {' | '.join(errs)}"
            written, blocked = safe_write_blocks(reply, repo, cfg)
            test_ok = True
            if exp.get("run_tests"):
                test_ok, _ = run_sandboxed_verification(repo, cfg, written)
            return _ai_judge_eval(
                case,
                {
                    "reply": reply[:8000],
                    "written": written,
                    "blocked": blocked,
                    "tests_passed": test_ok,
                },
            )

    return False, f"unknown eval kind: {kind!r}"


def run_suite(evals_dir: Path, platform_root: Path) -> dict[str, Any]:
    """Run all Copilot AI eval cases sorted by filename and return summary report."""
    require_copilot_tokens()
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
    parser = argparse.ArgumentParser(description="Run live Copilot AI SDLC continuous evals.")
    parser.add_argument(
        "--platform-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
    )
    parser.add_argument("--evals-dir", type=Path, default=None)
    parser.add_argument("--min-pass-rate", type=float, default=1.0)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    try:
        require_copilot_tokens()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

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
