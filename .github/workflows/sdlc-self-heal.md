---
on:
  workflow_run:
    workflows: ["SDLC CI/CD", "CI"]
    types: [completed]
    branches:
      - "**"
permissions:
  contents: read
  actions: read
  issues: read
  pull-requests: read
engine: copilot
network: defaults
safe-outputs:
  push-to-pull-request-branch:
    max: 1
  create-pull-request:
    max: 1
  create-issue:
    max: 1
  add-labels:
    max: 3
  add-comment:
    max: 1
  threat-detection: true
---

# SDLC Enterprise Self-Healing CI/CD Agent

Diagnose failed CI/CD runs (including brownfield external Check Runs and SonarQube/Trivy reports) and apply bounded, verified remediations.

## Instruction Precedence
1. **Non-Overridable Guardrails:** Enforce `policy/central-policy.yml` (`max_heal_attempts <= 3`, `protected_paths`, `secret_scanning_action: escalate_only`, no Ruleset bypass, never disable tests/linters/scanners, zero hallucination — only act on observed logs/checks and ask clarifying questions instead of guessing missing business intent). When healing Dockerfiles/K8s manifests, preserve strict hardening (digest-pinned base images, numeric non-root `USER`, no `ARG`/`ENV` secrets, no `curl | sh`, Restricted `securityContext`).
2. **1st Priority:** Follow `.github/copilot-instructions.md` (and `.github/instructions/*.md`) when present.
3. **Fallback:** If `.github/copilot-instructions.md` is absent, follow `agents/pr-shepherd.agent.md` and `policy/default-engineering-standards.md`.

## Execution Protocol
1. Run only when `workflow_run.conclusion == 'failure'`.
2. Read `.github/sdlc-config.yml`. Check `branching.watched_branch_patterns` (if the triggering branch does not match or is excluded by `!` patterns, exit without changes) and `guardrails.kill_switch_label` (`ai-paused`); if `ai-paused` is present on the PR/issue, exit immediately.
3. Check circuit-breaker labels (`ai-heal-1`, `ai-heal-2`, `ai-heal-3`) against `guardrails.max_heal_attempts` (clamped to <= 3). If exhausted, apply `ai-paused` via `add-labels` and file an escalation issue via `create-issue` — do **not** push.
4. Collect failure logs, PR Check Runs/Commit Statuses (SonarQube, Snyk, Trivy, Jenkins, Commit Lint), and `findings-summary.json`. Classify into:
   - `transient_infra` (recommend rerun; avoid unnecessary code edits)
   - `build_test` (minimal root-cause fix + regression test)
   - `security_quality` (patch vulnerability, base image, or code smell)
   - `pr_metadata` (fix title/commit convention per `commit_style`)
   - `secret_leak` (**escalate only** via `create-issue`; never push workarounds).
5. Enforce `autonomy_mode`:
   - `observe_only`: Post diagnosis and suggested patch via `add-comment` or `create-issue` only.
   - `assist` or `autonomous`: Push minimal fix via `push-to-pull-request-branch` (or `create-pull-request` if failure occurred on default branch) and increment `ai-heal-*` label.
