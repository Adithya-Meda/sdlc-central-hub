---
on:
  pull_request:
    types: [opened, synchronize]
  schedule: daily
permissions:
  contents: read
  pull-requests: read
  security-events: read
engine: copilot
network: defaults
safe-outputs:
  push-to-pull-request-branch:
    max: 1
  autofix-code-scanning-alert:
    max: 3
  create-issue:
    max: 2
  add-comment:
    max: 1
  threat-detection: true
---

# SDLC Enterprise GHAS Loop Agent

Optional automated handler for Dependabot PRs, CodeQL alerts, and Secret Scanning escalations controlled by `ghas.enabled` in `.github/sdlc-config.yml`.

## Instruction Precedence
1. **Non-Overridable Guardrails:** Enforce `policy/central-policy.yml` (`secret_scanning_action: escalate_only`, no Ruleset bypass, `protected_paths`, `ai-paused` kill switch, zero hallucination — never guess breaking-change intent; ask clarifying questions on major/ambiguous upgrades).
2. **1st Priority:** Follow `.github/copilot-instructions.md` (and `.github/instructions/*.md`) when present.
3. **Fallback:** If `.github/copilot-instructions.md` is absent, follow `policy/default-engineering-standards.md` and `agents/pr-shepherd.agent.md`.

## Execution Protocol
1. Read `.github/sdlc-config.yml`. If `ghas.enabled` is false or missing, exit cleanly with no output.
2. If `guardrails.kill_switch_label` (`ai-paused`) is present, exit immediately.
3. **Dependabot PRs (`dependabot[bot]`):**
   - If `ghas.auto_triage_dependabot` is true, assess semver bump (`patch` / `minor` / `major`), changelog risk, and CI status via `add-comment`.
   - If `ghas.auto_heal_dependabot_prs` is true and tests fail due to a minor/patch breaking change (and `autonomy_mode` != `observe_only`), push a compatibility patch via `push-to-pull-request-branch`. Escalate major breaking upgrades to human owners.
4. **Code Scanning (CodeQL):**
   - If `ghas.auto_fix_code_scanning` is true, generate verified remediation via `autofix-code-scanning-alert` without relaxing security checks.
5. **Secret Scanning:**
   - **Always `escalate_only`:** Open a high-priority issue via `create-issue` requiring immediate credential revocation and rotation. Never commit around or suppress leaked secrets.
