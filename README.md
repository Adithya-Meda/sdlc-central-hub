# SDLC Agentic Platform (Central Governance & Automation)

Central, customizable, Copilot-powered SDLC platform designed for a Hub-and-Spoke GitHub architecture. Downstream application repositories onboard with a single configuration file (`.github/sdlc-config.yml`) and thin reusable workflow callers while keeping their existing `.github/copilot-instructions.md` and CI pipelines intact.

## Repository Structure

- `policy/central-policy.yml`: Non-overridable enterprise guardrails (Copilot-only AI, strict threat detection, protected paths, max heal ceiling, `escalate_only` secret scanning, no Branch Ruleset bypass).
- `policy/default-engineering-standards.md`: Enterprise fallback standards applied automatically when a downstream repository has no `.github/copilot-instructions.md`.
- `policy/sdlc-config.schema.json`: Schema for downstream `.github/sdlc-config.yml`.
- `agents/*.agent.md`: Base custom agent roles (`/research`, `/design`, `/approve`, `/implement`, `/test`, `/docs`, `/fix-comments`, `/deploy`, `/rollback`).
- `policy/triage-playbooks.yml`: Declarative, extensible scenario routing registry (code/test regressions, CVEs, transient CI, persistent infra/cloud errors, DB locks, vendor outages, secret leaks, post-deploy incidents) extendable per repo via `.github/triage-playbooks.yml`.
- `scripts/`:
  - `triage_router.py`: Copilot AI scenario classifier and multi-channel escalation dispatcher (`SLACK_BOT_TOKEN` + `ALERT_WEBHOOK_URL`) consumed by `reusable-autonomous-triage.yml`.
  - `load_config.py`: Resolves `.github/sdlc-config.yml` (or legacy `.github/scripts/config.json`), auto-detects `main`/`master`/`develop`, maps work-type branch patterns (including sequential `{next_patch}`/`{next_seq}` such as `feature_v1.0.0` -> `feature_v1.0.1`), resolves multi-hop `promotion_chain` targets (`develop` -> `staging` -> `main`), and clamps settings to `central-policy.yml`.
  - `normalize_findings.py`: Normalizes SARIF (Trivy, CodeQL, Semgrep, Checkov, Gitleaks, Snyk) and SonarQube JSON into `findings-summary.json`.
  - `check_inspector.py`: Reads PR Check Runs and Commit Statuses for brownfield external CI/CD tools without requiring their tokens.
  - `gate_enforcer.py`: Dual-Mode Manual Approval Gate verifier (`CODEOWNERS` + non-bot collaborator check).
  - `agent_slash_runner.py`: Executes slash commands using Copilot with Priority 1 instruction resolution (repo `.github/copilot-instructions.md` first when present; otherwise central enterprise standards & agent specs, always bounded by `central-policy.yml`), `code-simplifier` pass, `verifier` pass, and Stage 1–3 artifact persistence.
  - `ui_visual_check.py`: Stage 4 UI CSP, `<script>`/`<link>` asset wiring, and optional headless Playwright screenshot verification.
  - `mcp_deploy_server.py`: Stage 5 environment-scoped stdio MCP server (`deploy_status`, `deploy_staging`, `request_production_approval`, `rollback_staging`) gated by `gate_enforcer.py`.
  - `local_worktree.py`: Local parallel `git worktree` creator and `pre-commit` hook installer for `build_hooks.py` + `verify_plan_sync.py`.
  - `control_band_monitor.py`, `chatops_responder.py`, `postmortem_loop.py`, `sdlc_metrics.py`, `run_evals.py`: Stage 4 & Stage 6 live Copilot AI continuous evals, Copilot AI telemetry control bands (Actions CI, PR cycle time, Prometheus 5xx), Slack ChatOps responder, `lessons/*.md` post-mortem generator, and OTLP/JSONL metrics export.
- `.github/workflows/reusable-*.yml`: Central `workflow_call` pipelines chaining every SDLC stage (`reusable-issueops.yml` -> `reusable-intent-design.yml` -> `reusable-design-build.yml` -> `reusable-ci.yml` + `reusable-security.yml` + `reusable-agent-evals.yml` -> `reusable-docker-k8s-deploy.yml` -> `reusable-closed-loop.yml` + `reusable-chatops.yml`).
- `.github/workflows/sdlc-*.md` & `*.lock.yml`: `gh-aw` (`engine: copilot`, read-only agent + `safe-outputs` + strict `threat-detection`) workflows compiled with `gh aw compile --strict` (Issue Triage, PR Review, Doc Sync, Self-Heal, GHAS Loop, Incident Triage).

## Continuous End-to-End AI-Native SDLC Loop

Each stage produces a version-controlled artifact that automatically triggers the next stage, bounded by human approval gates (`CODEOWNERS` PR merges & `production` Environment Required Reviewers):

1. **Plan (`intent/*.md`):** Opening an Issue with label `intent` (or `/intent`) automatically synthesizes `intent/issue-<N>-intent.md` and opens a PR.
2. **Design (`documentation/features/*-spec.md` & `*-plan.md`):** Merging `intent/*.md` to `main` automatically triggers `reusable-intent-design.yml` (`design-orchestrator` + `design-review`) and opens a spec/plan PR.
3. **Build (Implementation PR):** Merging `*-spec.md` or `*-plan.md` to `main` automatically triggers `reusable-design-build.yml` (`coding` + AI build hooks + `code-simplifier` + unit tests + `verifier`) and opens an Implementation PR.
4. **Test & Review Feedback Loop:** Opening the PR automatically runs `reusable-ci.yml` (unit tests, Copilot AI `ui_visual_check.py`, `verify_plan_sync.py`), `reusable-security.yml` (Trivy/Gitleaks + Copilot AI `normalize_findings.py`), `reusable-agent-evals.yml` (live Copilot evals), `sdlc-pr-review`, and `sdlc-self-heal`. Review changes requested or `@copilot` mentions trigger `/babysit`.
5. **Release & Deploy:** Merging the Implementation PR (after human `CODEOWNERS` approval) automatically builds immutable SHA images, deploys to `staging`, rehearses rollback, and pauses at the human `production` approval gate.
6. **Maintain & Closed Loop:** Hourly/failed-deploy `reusable-closed-loop.yml` and `reusable-chatops.yml` triage anomalies, execute authorized rollbacks, record `lessons/*.md` + regression evals, and open `intent/breach-*.md` PRs—restarting the loop from Stage 1.
- `templates/`: Starter `.github/sdlc-config.yml` and thin caller workflows for downstream repositories.
- `rollout/`: `repos.csv` and `sync_downstream.py` (`--dry-run` + PR-based multi-repo onboarding).

## Quick Verification

```bash
python -m unittest discover -s tests -v
python rollout/sync_downstream.py --dry-run
gh aw compile --strict
```

## Downstream Onboarding

1. In this central repo's **Settings -> Actions -> General -> Access**, allow access from repositories in your organization/user scope when sharing reusable workflows privately (or pass `PLATFORM_TOKEN` secret if cross-account/private).
2. Copy `templates/sdlc-config.example.yml` to `.github/sdlc-config.yml` in the downstream repository and customize branching, tools (`managed_tools: []` to keep existing SonarQube/CI untouched), and runtime.
3. Copy `templates/caller-ci-cd.yml` and `templates/caller-agents.yml` to `.github/workflows/` in the downstream repository.
