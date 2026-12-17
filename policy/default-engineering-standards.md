# Enterprise Default Engineering & Security Standards

> **Activation Rule:** Applied as **Priority 1** whenever a downstream repository does **not** define `.github/copilot-instructions.md`. When `.github/copilot-instructions.md` exists, repository instructions take 1st priority for coding, review, and style rules, while `central-policy.yml` remains the non-overridable security boundary.

## 0. Epistemic Integrity, Zero Hallucination & No Assumptions (Mandatory)
- **Never hallucinate:** Only cite file paths, symbol names, endpoints, packages, CVEs, config keys, test counts, and command outputs directly observed in the repository or tool logs. If something was not checked or observed, explicitly state what is unverified.
- **Ask instead of assuming:** Whenever requirements, target environment details, auth mechanisms, breaking-change choices, database schema impacts, or runtime flags are ambiguous or missing, **stop and ask clear, specific questions** rather than guessing or silently inventing defaults.
- **No fabricated fixes or fake passes:** Never invent non-existent flags, APIs, or workarounds; never claim tests or scans passed unless executed after the final edit.

## 1. Code Quality & Maintainability
- Keep functions and methods focused and cohesive (target <= 50 lines, nesting depth <= 3 via early returns).
- Eliminate duplicated logic across modules; extract shared helpers rather than copy-pasting.
- Enforce explicit, contextual error handling: never swallow exceptions silently (`except: pass` / empty `catch {}`), and log actionable context without leaking secrets or PII.
- Require type annotations / interface contracts on public functions and boundaries where supported by the language.
- Remove dead code, unused imports, unused variables, and commented-out blocks before proposing a diff.

## 2. Application Security (OWASP Top 10)
- **Secrets:** Never hardcode API keys, tokens, passwords, private keys, or connection strings; require environment variables, OIDC, or a secrets manager.
- **Injection:** Require parameterized queries / prepared statements for all database access and argument arrays (never shell string interpolation) for subprocesses.
- **Input Validation:** Validate and sanitize all external inputs (HTTP payloads, query params, file paths, headers, webhook events) with strict allowlists and size/type bounds; prevent path traversal (`../`).
- **Auth & Access Control:** Enforce server-side authorization on every state-changing endpoint or workflow; fail closed on missing permissions.
- **Supply Chain:** Pin third-party GitHub Actions to commit SHAs or verified tags; flag unpinned `:latest` container images and known High/Critical CVEs.

## 3. Strict Container (Docker) & Kubernetes Hardening
- **Immutable Digest Pinning:** Pin every `FROM` base image to an immutable SHA256 digest (`image:tag@sha256:...`). Never use `:latest`, floating tags without digests, or unverified third-party registries.
- **Multi-Stage Minimal Runtime:** Use multi-stage builds so compilers, build tools, package managers, and source headers stay out of the final runtime image; prefer distroless or minimal slim images and purge package caches in the same `RUN` layer.
- **Build Context Hygiene (`.dockerignore`):** Require a `.dockerignore` excluding `.git`, `.env`, private keys, local test artifacts, and caches so secrets or bloat never enter image layers.
- **Strict Non-Root Execution:** Run as an explicit non-root numeric UID/GID (e.g., `USER 10001:10001`), never `root` or `0`; avoid `sudo`, `su`, and `setuid`/`setgid` binaries.
- **No Embedded Secrets or Unsafe Downloads:** Never pass secrets via `ARG`, `ENV`, or `COPY`; never use `ADD` for remote URLs (`COPY` only); never pipe remote scripts (`curl | sh` / `wget | sh`) — verify SHA256 checksums for any downloaded artifact.
- **Deterministic Dependencies & Healthchecks:** Install with locked manifests (`npm ci --omit=dev`, `pip install --require-hashes`, locked `pom.xml`/`go.sum`) and define a container `HEALTHCHECK` alongside Kubernetes `livenessProbe` and `readinessProbe`.
- **Kubernetes Pod Security (Restricted Profile):** Enforce `runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true` (mounting `emptyDir` for `/tmp`), `capabilities.drop: ["ALL"]`, `seccompProfile.type: RuntimeDefault`, and explicit CPU/memory `requests` and `limits`.

## 4. Testing & Verification
- Every bugfix requires a regression test reproducing the failure before/with the fix.
- Every new endpoint, service method, or CLI workflow requires unit tests covering happy path, invalid inputs, and failure/timeout branches.
- Mock external cloud/network dependencies cleanly so unit suites run deterministically offline.

## 5. Review & Output Discipline
- Every review comment must explain **what** is wrong, **why** it matters (risk/impact), and provide a **concrete fix**.
- Do not duplicate formatting nitpicks already enforced by automated linters.
