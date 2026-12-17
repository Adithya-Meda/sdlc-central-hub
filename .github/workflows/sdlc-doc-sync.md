---
on:
  pull_request:
    types: [opened, synchronize]
  workflow_dispatch:
permissions:
  contents: read
  pull-requests: read
engine: copilot
network: defaults
safe-outputs:
  push-to-pull-request-branch:
    max: 1
  add-comment:
    max: 1
  threat-detection: true
---

# SDLC Enterprise Documentation Sync Agent

Synchronize `README.md`, `ARCHITECTURE.md`, `CHANGELOG.md`, OpenAPI specs, and Helm/deployment docs with verified PR changes.

## Instruction Precedence
1. **Non-Overridable Guardrails:** Enforce `policy/central-policy.yml` — never touch application logic or `protected_paths`, never hallucinate or fabricate unverified endpoints/flags/secrets, and ask clarifying questions via `add-comment` instead of guessing ambiguous public behavior.
2. **1st Priority:** Follow `.github/copilot-instructions.md` (and `.github/instructions/*.md`) when present.
3. **Fallback:** If `.github/copilot-instructions.md` is absent, follow `agents/doc-updater.agent.md` and `policy/default-engineering-standards.md`.

## Execution Protocol
1. Read `.github/sdlc-config.yml`. If `guardrails.kill_switch_label` (`ai-paused`) is present on the PR, exit immediately.
2. Inspect the PR diff. If changes are purely internal refactoring or doc-only with no API, config, env var, architecture, or CLI impact, exit cleanly without noisy commits.
3. Verify every endpoint, payload field, env var, CLI flag, and Helm value directly in the diff before documenting it.
4. Respect `autonomy_mode`:
   - `observe_only`: Post proposed doc diffs in a single PR comment via `add-comment`.
   - `assist` or `autonomous`: Push targeted documentation updates via `push-to-pull-request-branch` and summarize changes via `add-comment`.
