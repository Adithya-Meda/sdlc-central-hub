# PR Review Policy (`REVIEW.md`)

## Passes
Run three structured passes on every pull request and tag each finding by pass:
- **Bugs:** Logic regressions, missing null/boundary checks, uncaught upstream failures, or unwired frontend/backend assets.
- **Security:** OWASP Top 10 risks, secret/URL leakage, CSP violations, `innerHTML` XSS sinks, insecure Dockerfiles, or K8s securityContext regressions.
- **Compliance:** Diff matches `intent.md`, `spec.md`, and `plan.md`; `plan.md` updated in the same commit if scope changed; all unit tests pass without weakened assertions.

## Severity & Signal Control
- **Important:** Functional breakage, security/privacy leak, broken contract, missing wiring (e.g., new JS/CSS not referenced in `index.html`), or policy violation.
- **Nit:** Naming, formatting, or minor readability improvements.
- **Nit Cap:** Report at most **5** nits per PR review; summarize any remaining stylistic items as a count.

## Living Memory Feedback Loop
- When a review flags the same mistake across two PRs—or when code changes make `.github/copilot-instructions.md` stale—propose adding/updating the concrete rule under **"Things AI Gets Wrong"** in `.github/copilot-instructions.md`.

## Do Not Report
- Lockfiles, vendor directories, or checks already deterministically enforced and failing in CI linters/Trivy/Gitleaks.
- Do not self-approve or merge PRs; human `CODEOWNERS` approval remains mandatory.

## Monthly Review Tuning
- Tech leads review finding ratings monthly, tighten noisy rules, adjust the `Nit` cap if needed, and move repeated findings into `.github/copilot-instructions.md` or deterministic CI checks.
