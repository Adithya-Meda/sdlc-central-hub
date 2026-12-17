"""Unit tests for central SDLC config clamping, findings normalization, and gates."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "rollout"))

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
from control_band_monitor import evaluate_bands_config, evaluate_western_electric  # noqa: E402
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
from run_evals import evaluate_case, run_suite  # noqa: E402
from sdlc_metrics import build_sdlc_metrics_summary  # noqa: E402
from sync_downstream import load_and_validate_inventory  # noqa: E402
from ui_visual_check import verify_ui_directory  # noqa: E402
from verify_plan_sync import check_plan_drift  # noqa: E402

POLICY_PATH = ROOT / "policy" / "central-policy.yml"


class PlatformTests(unittest.TestCase):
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

    def test_safe_write_blocks_protected_paths_and_destructive_sql(self) -> None:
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

    def test_sarif_normalization(self) -> None:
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

    def test_gate_enforcer_rejects_bots(self) -> None:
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

    def test_blocks_insecure_dockerfiles(self) -> None:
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

            hop1 = resolve_promotion_target(cfg, "develop")
            self.assertEqual(
                hop1,
                {"source_branch": "develop", "target_branch": "staging", "auto_open_pr": True},
            )
            hop2 = resolve_promotion_target(cfg, "staging")
            self.assertEqual(
                hop2,
                {"source_branch": "staging", "target_branch": "master", "auto_open_pr": True},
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

        md_wrapped = "```markdown\n## Design Spec\n- Point A\n```"
        rendered_design = format_comment_markdown(md_wrapped, "/design")
        self.assertNotIn("```markdown", rendered_design)
        self.assertIn("## Design Spec", rendered_design)

        impl_reply = (
            "Implemented requested changes.\n\n"
            "```file:services/advisor-service/src/advisor.js\n"
            "console.log('code');\n"
            "```"
        )
        rendered_impl = format_comment_markdown(
            impl_reply,
            "/implement",
            written=["services/advisor-service/src/advisor.js"],
            blocked=["deploy/helm/ekofuse/templates/ingress-hpa-netpol.yaml (protected path)"],
        )
        self.assertNotIn("```file:", rendered_impl)
        self.assertIn("### Applied File Changes", rendered_impl)
        self.assertIn("`services/advisor-service/src/advisor.js`", rendered_impl)
        self.assertIn("### Blocked by Policy Guardrails", rendered_impl)

    def test_pre_approval_verdict_and_human_approve_gate(self) -> None:
        branch_spec = {"branch": "feature_v1.0.2", "target_base": "main"}
        passed_ctx = "## Design Review Audit — Issue #23\n- **Verdict:** `PASS`"
        self.assertEqual(extract_latest_design_verdict(passed_ctx), "PASS")
        approved_md = build_human_approval_comment(
            "23", branch_spec, "Adithya-Meda", "OWNER", passed_ctx
        )
        self.assertIn("`APPROVED`", approved_md)
        self.assertIn("Ready for `/implement`: `YES`", approved_md)

        blocked_ctx = "## Design Review Audit — Issue #23\n- **Verdict:** `CHANGES_REQUESTED`"
        pending_md = build_human_approval_comment(
            "23", branch_spec, "Adithya-Meda", "OWNER", blocked_ctx
        )
        self.assertIn("`PENDING_REMEDIATION`", pending_md)
        self.assertIn("Ready for `/implement`: `NO`", pending_md)

        waived_md = build_human_approval_comment(
            "23", branch_spec, "Adithya-Meda", "OWNER", blocked_ctx, "override"
        )
        self.assertIn("`APPROVED`", waived_md)
        self.assertIn("Ready for `/implement`: `YES`", waived_md)

    def test_playbook_hooks_plan_sync_bands_postmortem_chatops_and_evals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "CODEOWNERS").write_text("* @Adithya-Meda\n", encoding="utf-8")
            (repo / ".github" / "sdlc-config.yml").write_text(
                "version: 1\nautonomy_mode: autonomous\n", encoding="utf-8"
            )
            cfg = load_and_clamp_config(repo, POLICY_PATH)

            # Test-tampering protection hook blocks edits to existing test files during heal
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

            # Plan sync check catches drift and accepts matching updates
            plan_file = repo / "documentation" / "features" / "issue-1-plan.md"
            plan_file.parent.mkdir(parents=True, exist_ok=True)
            plan_file.write_text("## Files that change\n- `services/api/src/index.js`\n", encoding="utf-8")
            ok_drift, unlisted = check_plan_drift(
                ["services/api/src/index.js", "services/api/src/extra.js"], [plan_file]
            )
            self.assertFalse(ok_drift)
            self.assertEqual(unlisted, ["services/api/src/extra.js"])

            # Control band Western Electric 3sigma evaluation
            band_eval = evaluate_western_electric([0.01, 0.02, 0.01, 0.02, 0.01, 0.35])
            self.assertEqual(band_eval["tier"], "3sigma")

            # Post-mortem lesson + regression eval generation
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

            # ChatOps confirmation gate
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

            # Metrics aggregation
            metrics = build_sdlc_metrics_summary(repo_root=repo)
            self.assertEqual(metrics["artifacts"]["lesson_count"], 1)

        # Full 20-case golden eval suite must pass 100%
        eval_report = run_suite(ROOT / "evals" / "cases", ROOT)
        self.assertEqual(eval_report["total"], 20)
        self.assertEqual(eval_report["pass_rate"], 1.0)

    def test_stage_artifact_persistence_ui_check_mcp_and_live_eval_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".github").mkdir()
            (repo / ".github" / "CODEOWNERS").write_text("* @Adithya-Meda\n", encoding="utf-8")
            (repo / ".github" / "sdlc-config.yml").write_text(
                "version: 1\nautonomy_mode: assist\ndeployment:\n  runtime: ecs_fargate\n",
                encoding="utf-8",
            )

            # Stage 1-3 artifact persistence prior to /implement
            intent_written = persist_stage_artifact(
                "/intent", repo, "7", "Add recycling lookup", "Problem text", "# Intent: Add lookup", ""
            )
            spec_written = persist_stage_artifact(
                "/design",
                repo,
                "7",
                "Add recycling lookup",
                "Problem text",
                "## Design\nTouch `services/web-ui/src/app.js`.",
                "",
            )
            plan_written = persist_stage_artifact(
                "/approve",
                repo,
                "7",
                "Add recycling lookup",
                "Problem text",
                "APPROVED",
                "Update `services/web-ui/src/app.js`.",
            )
            self.assertEqual(intent_written, ["intent/issue-7-intent.md"])
            self.assertEqual(spec_written, ["documentation/features/issue-7-spec.md"])
            self.assertEqual(plan_written, ["documentation/features/issue-7-plan.md"])

            # UI CSP and asset-wiring check catches unwired JS and passes clean UI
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
            ui_fail = verify_ui_directory(ui_dir)
            self.assertFalse(ui_fail["ok"])
            self.assertIn("unwired frontend asset", ui_fail["errors"][0])

            # MCP deploy server enforces CODEOWNERS gate on production approval
            blocked = execute_mcp_tool(
                "request_production_approval",
                {"repo": "Adithya-Meda/ekofuse-sdlc-client", "actor": "github-actions[bot]", "association": "OWNER"},
                repo_root=repo,
                policy_path=POLICY_PATH,
                dry_run=True,
            )
            self.assertFalse(blocked["ok"])
            allowed = execute_mcp_tool(
                "request_production_approval",
                {"repo": "Adithya-Meda/ekofuse-sdlc-client", "actor": "Adithya-Meda", "association": "OWNER"},
                repo_root=repo,
                policy_path=POLICY_PATH,
                dry_run=True,
            )
            self.assertTrue(allowed["ok"])

            # live_copilot eval skips cleanly when SDLC_RUN_LIVE_EVALS is unset
            ok_skip, detail = evaluate_case(
                {"id": "live-demo", "kind": "live_copilot", "input": {"prompt": "hi"}, "expected": {}},
                ROOT,
            )
            self.assertTrue(ok_skip)
            self.assertIn("skipped live_copilot", detail)


if __name__ == "__main__":
    unittest.main()
