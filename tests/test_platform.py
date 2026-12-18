"""Unit tests for central SDLC config clamping and Copilot AI check pipelines."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "rollout"))

import ai_check_runner  # noqa: E402
from agent_slash_runner import (  # noqa: E402
    COMMAND_TO_ROLE,
    COMMENT_ONLY_COMMANDS,
    PR_CREATING_COMMANDS,
    build_human_approval_comment,
    extract_latest_design_verdict,
    format_comment_markdown,
    load_layered_instructions,
    persist_stage_artifact,
    safe_write_blocks,
)
from build_hooks import evaluate_write_hook  # noqa: E402
from chatops_responder import evaluate_chatops_request  # noqa: E402
from control_band_monitor import evaluate_western_electric  # noqa: E402
from gate_enforcer import is_authorized_approver  # noqa: E402
from load_config import (  # noqa: E402
    get_allowed_deploy_environments,
    load_and_clamp_config,
    match_branch_pattern,
    resolve_branch_spec,
    resolve_promotion_target,
)
from mcp_deploy_server import execute_mcp_tool  # noqa: E402
from normalize_findings import parse_sarif_file  # noqa: E402
from postmortem_loop import generate_postmortem_artifacts  # noqa: E402
from run_evals import evaluate_case, main as run_evals_main, run_suite  # noqa: E402
from sdlc_metrics import build_sdlc_metrics_summary  # noqa: E402
from sync_downstream import load_and_validate_inventory  # noqa: E402
from triage_router import (  # noqa: E402
    classify_failure_with_ai,
    format_escalation_markdown,
    load_triage_playbooks,
)
from ui_visual_check import verify_ui_directory  # noqa: E402
from verify_plan_sync import check_plan_drift  # noqa: E402

POLICY_PATH = ROOT / "policy" / "central-policy.yml"


def _simulated_copilot_ai(
    system_prompt: str,
    user_prompt: str,
    token_candidates: list[tuple[str, str]],
    model: str,
    use_custom_models_url: bool,
    has_cli: bool,
    repo_root: Path | None = None,
) -> tuple[str | None, list[str]]:
    """Offline mock simulating GitHub Copilot AI JSON responses for unit tests."""
    payload = json.loads(user_prompt) if user_prompt.strip().startswith("{") else {}

    if "`build-write-guard`" in system_prompt:
        rel = payload.get("rel_path", "")
        content = payload.get("content", "")
        if not payload.get("target_within_repo", True):
            return json.dumps({"decision": "BLOCK", "hook": "path-boundary", "reason": "traversal"}), []
        if any(rel.startswith(p.rstrip("*")) or rel == p.rstrip("/") for p in payload.get("protected_paths", [])):
            return json.dumps({"decision": "BLOCK", "hook": "protected-paths", "reason": f"protected path: {rel}"}), []
        if payload.get("task_mode") in {"bugfix", "heal"} and not payload.get("allow_test_edits", True) and payload.get("target_exists") and ("test" in rel.lower()):
            return json.dumps({"decision": "BLOCK", "hook": "test-tamper-lock", "reason": "test locked"}), []
        if "AKIA" in content or "ghp_" in content or "PRIVATE KEY" in content:
            return json.dumps({"decision": "BLOCK", "hook": "secret-guard", "reason": "credential leak"}), []
        if "DROP TABLE" in content.upper():
            return json.dumps({"decision": "BLOCK", "hook": "destructive-pattern", "reason": "destructive SQL"}), []
        if rel.lower().endswith("dockerfile") and ("USER root" in content or ":latest" in content or "ENV API_KEY=" in content):
            return json.dumps({"decision": "BLOCK", "hook": "dockerfile-policy", "reason": "violates strict Dockerfile policy"}), []
        return json.dumps({"decision": "ALLOW", "hook": "pre-write-guard", "reason": "ok"}), []

    if "`post-write-syntax`" in system_prompt:
        return json.dumps({"decision": "ALLOW", "reason": "valid syntax"}), []

    if "`findings-triage`" in system_prompt:
        out = [
            {
                "tool": it.get("tool", "Trivy"),
                "rule_id": it.get("rule_id", "unknown"),
                "severity": "HIGH" if it.get("level") == "error" else "LOW",
                "blocking": it.get("level") == "error",
                "file": it.get("file", ""),
                "line": it.get("line", 0),
                "message": it.get("message", ""),
            }
            for it in payload.get("raw_items", [])
        ]
        return json.dumps({"findings": out}), []

    if "`gate-enforcer-audit`" in system_prompt:
        actor = str(payload.get("actor", "")).lower()
        assoc = payload.get("author_association", "")
        if not actor or actor.endswith("[bot]") or actor == "github-actions":
            return json.dumps({"authorized": False, "reason": "bot rejected"}), []
        if assoc not in {"OWNER", "MEMBER", "COLLABORATOR"}:
            return json.dumps({"authorized": False, "reason": "association unauthorized"}), []
        return json.dumps({"authorized": True, "reason": f"approved by {actor}"}), []

    if "`plan-sync-audit`" in system_prompt:
        changed = payload.get("changed_files", [])
        if any(f.endswith("-plan.md") for f in changed):
            return json.dumps({"ok": True, "unlisted_files": [], "reason": "plan updated"}), []
        plans_blob = "\n".join(payload.get("plans", {}).values())
        unlisted = [
            f for f in changed
            if not f.startswith(("documentation/", "intent/", "lessons/", "evals/", "metrics/")) and f not in plans_blob
        ]
        return json.dumps({"ok": len(unlisted) == 0, "unlisted_files": unlisted, "reason": "checked"}), []

    if "`control-band-anomaly`" in system_prompt:
        series = payload.get("series", [])
        if len(series) < 4:
            return json.dumps({"status": "insufficient_history", "tier": "normal", "rule": "short"}), []
        is_3sig = series[-1] > (sum(series[:-1]) / len(series[:-1])) * 3
        return json.dumps({"status": "breach" if is_3sig else "healthy", "tier": "3sigma" if is_3sig else "normal", "rule": "spike"}), []

    if "`chatops-incident-triage`" in system_prompt:
        msg = payload.get("message", "").strip().lower()
        if msg in {"go.", "go", "approve", "confirm"}:
            if not payload.get("authorized"):
                return json.dumps({"action": "deny_rollback", "reply": "Denied."}), []
            return json.dumps({"action": "execute_rollback", "reply": "Executing rollback."}), []
        return json.dumps({"action": "diagnose", "reply": "Investigating."}), []

    if "`ui-csp-and-wiring-audit`" in system_prompt:
        files = payload.get("files", {})
        html_txt = files.get("index.html", "")
        unwired = [k for k in files if k.endswith((".js", ".css")) and k not in html_txt]
        if unwired:
            return json.dumps({"ok": False, "referenced_assets": ["app.js"], "errors": [f"unwired frontend asset: {unwired[0]}"]}), []
        return json.dumps({"ok": True, "referenced_assets": ["app.js"], "errors": []}), []

    if "`autonomous-triage-router`" in system_prompt:
        sig = payload.get("signal_summary", "").lower()
        if "sts:assumerole" in sig or "ecs" in sig or "iam" in sig:
            return json.dumps({
                "scenario_id": "persistent_infra_or_cloud",
                "action": "escalate_only",
                "root_cause": "AWS IAM/ECS infra permission error",
                "fix_instructions": "",
                "escalation_message": "Infra issue detected; verify OIDC role and ECS cluster with Infra team.",
            }), []
        return json.dumps({
            "scenario_id": "code_or_test_regression",
            "action": "auto_fix_loop",
            "root_cause": "Unit test assertion failed in handler",
            "fix_instructions": "Fix return status code in server.js",
            "escalation_message": "Code fix failed after max attempts.",
        }), []

    if "`eval-" in system_prompt:
        return json.dumps({"passed": True, "detail": "Copilot AI eval verified"}), []

    return "```file:src/ok.py\nprint('ok')\n```", []


class PlatformTests(unittest.TestCase):
    def test_ai_checks_fail_fast_without_copilot_token(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in {"COPILOT_GITHUB_TOKEN", "GH_MODELS_TOKEN", "SDLC_ALLOW_GITHUB_TOKEN_AI"}}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with self.assertRaises(RuntimeError):
                ai_check_runner.require_copilot_tokens()
            with tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                (repo / ".github").mkdir()
                (repo / ".github" / "CODEOWNERS").write_text("* @alice\n", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    is_authorized_approver("alice", "OWNER", repo / ".github" / "CODEOWNERS")
                with mock.patch.object(sys, "argv", ["run_evals.py"]):
                    self.assertEqual(run_evals_main(), 1)

    def test_clamps_heal_attempts_and_resolves_custom_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            gh_dir = repo / ".github"
            gh_dir.mkdir()
            (gh_dir / "sdlc-config.yml").write_text(
                "version: 1\n"
                "autonomy_mode: autonomous\n"
                "ai_engine: copilot\n"
                "branching:\n"
                "  default_branch: master\n"
                "  rules:\n"
                "    bugfix:\n"
                "      branch: 'efix/{id}-{slug}'\n"
                "      target_base: auto\n"
                "guardrails:\n"
                "  max_heal_attempts: 99\n"
                "ghas:\n"
                "  enabled: true\n"
                "  secret_scanning_action: escalate_only\n",
                encoding="utf-8",
            )
            cfg = load_and_clamp_config(repo, POLICY_PATH)
            self.assertEqual(cfg["guardrails"]["max_heal_attempts"], 3)
            self.assertEqual(cfg["branching"]["resolved_default_branch"], "master")
            spec = resolve_branch_spec(cfg, "bugfix", 42, "Fix Login Null Check")
            self.assertEqual(spec["branch"], "efix/42-fix-login-null-check")
            self.assertEqual(spec["target_base"], "master")

    def test_blocks_non_copilot_engine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            gh_dir = repo / ".github"
            gh_dir.mkdir()
            (gh_dir / "sdlc-config.yml").write_text(
                "version: 1\nai_engine: external-llm\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_and_clamp_config(repo, POLICY_PATH)

    @mock.patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "test-token"})
    @mock.patch("ai_check_runner.invoke_copilot", side_effect=_simulated_copilot_ai)
    def test_safe_write_blocks_protected_paths_and_destructive_sql(self, _mock_ai: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(
                "version: 1\nautonomy_mode: autonomous\n",
                encoding="utf-8",
            )
            cfg = load_and_clamp_config(repo, POLICY_PATH)
            reply = (
                "```file:.github/workflows/evil.yml\nname: bad\n```\n"
                "```file:migrations/01.sql\nDROP TABLE users;\n```\n"
                "```file:src/ok.py\nprint('ok')\n```"
            )
            written, blocked = safe_write_blocks(reply, repo, cfg)
            self.assertEqual(written, ["src/ok.py"])
            self.assertEqual(len(blocked), 2)

    @mock.patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "test-token"})
    @mock.patch("ai_check_runner.invoke_copilot", side_effect=_simulated_copilot_ai)
    def test_sarif_normalization(self, _mock_ai: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sarif = Path(tmp) / "trivy.sarif"
            sarif.write_text(
                json.dumps(
                    {
                        "runs": [
                            {
                                "tool": {"driver": {"name": "Trivy", "rules": []}},
                                "results": [
                                    {
                                        "ruleId": "CVE-2026-0001",
                                        "level": "error",
                                        "message": {"text": "Critical vuln"},
                                        "locations": [
                                            {
                                                "physicalLocation": {
                                                    "artifactLocation": {"uri": "Dockerfile"},
                                                    "region": {"startLine": 3},
                                                }
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            findings = parse_sarif_file(sarif, "HIGH")
            self.assertEqual(len(findings), 1)
            self.assertTrue(findings[0]["blocking"])

    @mock.patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "test-token"})
    @mock.patch("ai_check_runner.invoke_copilot", side_effect=_simulated_copilot_ai)
    def test_gate_enforcer_rejects_bots(self, _mock_ai: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            co = Path(tmp) / "CODEOWNERS"
            co.write_text("* @alice\n", encoding="utf-8")
            ok_bot, _ = is_authorized_approver("github-actions[bot]", "OWNER", co, True)
            ok_human, _ = is_authorized_approver("alice", "OWNER", co, True)
            self.assertFalse(ok_bot)
            self.assertTrue(ok_human)

    def test_rollout_inventory_validates_csv(self) -> None:
        rows = load_and_validate_inventory(ROOT / "rollout" / "repos.csv")
        self.assertGreaterEqual(len(rows), 1)

    def test_doc_updater_agent_mapped_and_layered(self) -> None:
        self.assertEqual(COMMAND_TO_ROLE["/docs"], "doc-updater")
        self.assertTrue((ROOT / "agents" / "doc-updater.agent.md").is_file())
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "copilot-instructions.md").write_text(
                "Keep docs concise.\n",
                encoding="utf-8",
            )
            cfg = load_and_clamp_config(repo, POLICY_PATH)
            prompt, source = load_layered_instructions(repo, ROOT, "doc-updater", cfg)
            self.assertEqual(source, "repo_copilot_instructions")
            self.assertIn("Priority 1 — Repository Copilot Instructions", prompt)
            self.assertIn("Keep docs concise.", prompt)
            self.assertIn("Documentation & Changelog Update Agent", prompt)

    def test_falls_back_to_central_standards_when_no_copilot_instructions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            cfg = load_and_clamp_config(repo, POLICY_PATH)
            prompt, source = load_layered_instructions(repo, ROOT, "coding", cfg)
            self.assertEqual(source, "central_agent_fallback")
            self.assertIn("Priority 1 (Fallback) — Central Enterprise Engineering", prompt)
            self.assertIn("Enterprise Default Engineering & Security Standards", prompt)
            self.assertIn("Implementation Coding Agent", prompt)

    @mock.patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "test-token"})
    @mock.patch("ai_check_runner.invoke_copilot", side_effect=_simulated_copilot_ai)
    def test_blocks_insecure_dockerfiles(self, _mock_ai: mock.MagicMock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(
                "version: 1\nautonomy_mode: autonomous\n",
                encoding="utf-8",
            )
            cfg = load_and_clamp_config(repo, POLICY_PATH)
            reply = (
                "```file:services/api/Dockerfile\n"
                "FROM node:latest\n"
                "USER root\n"
                "ENV API_KEY=hardcoded\n"
                "```\n"
                "```file:services/web/Dockerfile\n"
                "FROM nginx:1.27-alpine@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\n"
                "USER 10001:10001\n"
                "```"
            )
            written, blocked = safe_write_blocks(reply, repo, cfg)
            self.assertEqual(written, ["services/web/Dockerfile"])
            self.assertEqual(len(blocked), 1)
            self.assertIn("violates strict Dockerfile policy", blocked[0])

    def test_wildcard_branch_matching_and_deploy_env_filtering(self) -> None:
        patterns = ["main", "de/*", "release/**", "!de/wip-*"]
        self.assertTrue(match_branch_pattern("main", patterns))
        self.assertTrue(match_branch_pattern("de/123-auth", patterns))
        self.assertTrue(match_branch_pattern("release/2026/v1", patterns))
        self.assertFalse(match_branch_pattern("de/wip-experiment", patterns))
        self.assertFalse(match_branch_pattern("feature/other", patterns))
        self.assertTrue(match_branch_pattern("anything/custom", ["**"]))

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(
                "version: 1\n"
                "deployment:\n"
                "  runtime: kubernetes_helm\n"
                "  environments:\n"
                "    - name: staging\n"
                "      branch_patterns: ['develop', 'release/*']\n"
                "    - name: production\n"
                "      branch_patterns: ['main', 'release/*']\n",
                encoding="utf-8",
            )
            cfg = load_and_clamp_config(repo, POLICY_PATH)
            self.assertEqual(get_allowed_deploy_environments(cfg, "develop"), ["staging"])
            self.assertEqual(
                get_allowed_deploy_environments(cfg, "release/v1.0"),
                ["staging", "production"],
            )
            self.assertEqual(get_allowed_deploy_environments(cfg, "de/99-feat"), [])

    def test_sequential_branch_creation_and_promotion_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "sdlc-config.yml").write_text(
                "version: 1\n"
                "branching:\n"
                "  default_branch: master\n"
                "  promotion_chain:\n"
                "    - branch: develop\n"
                "      next_target: staging\n"
                "      auto_open_pr: true\n"
                "    - branch: staging\n"
                "      next_target: auto\n"
                "      auto_open_pr: true\n"
                "  rules:\n"
                "    feature:\n"
                "      branch: 'feature_v1.0.{next_patch}'\n"
                "      target_base: develop\n"
                "    hotfix:\n"
                "      branch: 'hotfix_v{next_seq}'\n"
                "      target_base: auto\n",
                encoding="utf-8",
            )
            cfg = load_and_clamp_config(repo, POLICY_PATH)
            first = resolve_branch_spec(cfg, "feature", 10, "Initial", existing_branches=["develop", "master"])
            self.assertEqual(first, {"branch": "feature_v1.0.0", "target_base": "develop"})
            second = resolve_branch_spec(
                cfg,
                "feature",
                11,
                "Next",
                existing_branches=["develop", "feature_v1.0.0", "feature_v1.0.1"],
            )
            self.assertEqual(second, {"branch": "feature_v1.0.2", "target_base": "develop"})
            hotfix = resolve_branch_spec(cfg, "hotfix", 12, "Urgent", existing_branches=["hotfix_v1"])
            self.assertEqual(hotfix, {"branch": "hotfix_v2", "target_base": "master"})
            self.assertEqual(
                resolve_promotion_target(cfg, "develop"),
                {"source_branch": "develop", "target_branch": "staging", "auto_open_pr": True},
            )
            self.assertIsNone(resolve_promotion_target(cfg, "master"))

    def test_comment_only_commands_and_markdown_formatting(self) -> None:
        self.assertEqual(COMMENT_ONLY_COMMANDS, {"/intent", "/research", "/design", "/approve"})
        self.assertEqual(PR_CREATING_COMMANDS, {"/implement"})
        wrapped = (
            "Intro line.\n\n"
            "```file:documentation/features/issue-20-research.md\n"
            "## Requirement Research Summary\n"
            "- Item 1\n"
            "```"
        )
        rendered_research = format_comment_markdown(wrapped, "/research")
        self.assertNotIn("```file:", rendered_research)
        self.assertIn("## Requirement Research Summary", rendered_research)

    def test_pre_approval_verdict_and_human_approve_gate(self) -> None:
        branch_spec = {"branch": "feature_v1.0.2", "target_base": "main"}
        passed_ctx = "## Design Review Audit — Issue #23\n- **Verdict:** `PASS`"
        self.assertEqual(extract_latest_design_verdict(passed_ctx), "PASS")
        approved_md = build_human_approval_comment(
            "23", branch_spec, "Adithya-Meda", "OWNER", passed_ctx
        )
        self.assertIn("`APPROVED`", approved_md)
        self.assertIn("Ready for `/implement`: `YES`", approved_md)

    @mock.patch.dict(os.environ, {"COPILOT_GITHUB_TOKEN": "test-token"})
    @mock.patch("run_evals.invoke_copilot", side_effect=_simulated_copilot_ai)
    @mock.patch("ai_check_runner.invoke_copilot", side_effect=_simulated_copilot_ai)
    def test_ai_hooks_plan_sync_bands_postmortem_chatops_and_evals(
        self, _mock_ai: mock.MagicMock, _mock_live: mock.MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "CODEOWNERS").write_text("* @Adithya-Meda\n", encoding="utf-8")
            (repo / ".github" / "sdlc-config.yml").write_text(
                "version: 1\nautonomy_mode: autonomous\n", encoding="utf-8"
            )
            cfg = load_and_clamp_config(repo, POLICY_PATH)

            existing_test = repo / "services" / "api" / "test" / "api.test.js"
            existing_test.parent.mkdir(parents=True, exist_ok=True)
            existing_test.write_text("assert(true);\n", encoding="utf-8")
            hook_res = evaluate_write_hook(
                "services/api/test/api.test.js",
                "// deleted test\n",
                repo,
                cfg,
                task_mode="heal",
                allow_test_edits=False,
            )
            self.assertEqual(hook_res["decision"], "BLOCK")
            self.assertEqual(hook_res["hook"], "test-tamper-lock")

            plan_file = repo / "documentation" / "features" / "issue-1-plan.md"
            plan_file.parent.mkdir(parents=True, exist_ok=True)
            plan_file.write_text("## Files that change\n- `services/api/src/index.js`\n", encoding="utf-8")
            ok_drift, unlisted = check_plan_drift(
                ["services/api/src/index.js", "services/api/src/extra.js"], [plan_file]
            )
            self.assertFalse(ok_drift)
            self.assertEqual(unlisted, ["services/api/src/extra.js"])

            band_eval = evaluate_western_electric([0.01, 0.02, 0.01, 0.02, 0.01, 0.35])
            self.assertEqual(band_eval["tier"], "3sigma")

            pm = generate_postmortem_artifacts(
                repo,
                title="checkout-cache-5xx",
                metric="post_deploy_5xx_rate",
                root_cause="Missing tenant_id in cache key.",
                rollback_target="rev-12",
                expected_guardrail="Verify cache keys include tenant_id.",
                date_str="2026-12-17",
            )
            self.assertTrue((repo / pm["lesson_file"]).is_file())
            self.assertTrue((repo / pm["eval_file"]).is_file())

            denied = evaluate_chatops_request(
                requester="external-user",
                association="NONE",
                message="Go.",
                codeowners_path=repo / ".github" / "CODEOWNERS",
            )
            self.assertEqual(denied["action"], "deny_rollback")
            allowed = evaluate_chatops_request(
                requester="Adithya-Meda",
                association="OWNER",
                message="Go.",
                codeowners_path=repo / ".github" / "CODEOWNERS",
            )
            self.assertEqual(allowed["action"], "execute_rollback")

            metrics = build_sdlc_metrics_summary(repo_root=repo)
            self.assertEqual(metrics["artifacts"]["lesson_count"], 1)

            intent_written = persist_stage_artifact(
                "/intent", repo, "7", "Add recycling lookup", "Problem text", "# Intent: Add lookup", ""
            )
            self.assertEqual(intent_written, ["intent/issue-7-intent.md"])

            ui_dir = repo / "services" / "web-ui" / "src"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<html><head><meta http-equiv="Content-Security-Policy" content="default-src \'self\'"></head>'
                '<body><script src="./app.js"></script></body></html>',
                encoding="utf-8",
            )
            (ui_dir / "app.js").write_text("console.log('clean');\n", encoding="utf-8")
            self.assertTrue(verify_ui_directory(ui_dir)["ok"])
            (ui_dir / "extra.js").write_text("console.log('unwired');\n", encoding="utf-8")
            self.assertFalse(verify_ui_directory(ui_dir)["ok"])

            blocked = execute_mcp_tool(
                "request_production_approval",
                {"repo": "Adithya-Meda/ekofuse-sdlc-client", "actor": "github-actions[bot]", "association": "OWNER"},
                repo_root=repo,
                policy_path=POLICY_PATH,
                dry_run=True,
            )
            self.assertFalse(blocked["ok"])

            ok_live, _ = evaluate_case(
                {"id": "live-demo", "kind": "live_copilot", "input": {"prompt": "hi"}, "expected": {}},
                ROOT,
            )
            self.assertTrue(ok_live)

            # Extensible triage playbooks: central defaults + downstream overrides
            (repo / ".github" / "triage-playbooks.yml").write_text(
                "version: 1\nscenarios:\n  - id: custom_quota\n    description: quota\n    action: escalate_only\n    notify_target: infra-team\n",
                encoding="utf-8",
            )
            playbooks = load_triage_playbooks(repo, ROOT)
            scenario_ids = {s["id"] for s in playbooks["scenarios"]}
            self.assertIn("persistent_infra_or_cloud", scenario_ids)
            self.assertIn("custom_quota", scenario_ids)

            infra_dec = classify_failure_with_ai(
                playbooks=playbooks,
                signal_summary="sts:AssumeRoleWithWebIdentity AccessDenied on ECS deploy",
                heal_attempts_used=0,
                max_heal_attempts=3,
                repo_root=repo,
            )
            self.assertEqual(infra_dec["action"], "escalate_only")
            self.assertEqual(infra_dec["notify_target"], "infra-team")
            self.assertIn("Infra team", format_escalation_markdown(infra_dec))

            code_dec = classify_failure_with_ai(
                playbooks=playbooks,
                signal_summary="AssertionError in unit test",
                heal_attempts_used=0,
                max_heal_attempts=3,
                repo_root=repo,
            )
            self.assertEqual(code_dec["action"], "auto_fix_loop")
            exhausted_dec = classify_failure_with_ai(
                playbooks=playbooks,
                signal_summary="AssertionError in unit test",
                heal_attempts_used=3,
                max_heal_attempts=3,
                repo_root=repo,
            )
            self.assertEqual(exhausted_dec["action"], "escalate_only")

        eval_report = run_suite(ROOT / "evals" / "cases", ROOT)
        self.assertEqual(eval_report["total"], 20)
        self.assertEqual(eval_report["pass_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
