---
name: testing-and-verification
description: Enforce deterministic offline tests, no-test-tampering during bugfixes, and pre-PR self-verification evidence.
---

# Testing & Self-Verification Standard

1. Always run the service unit test suite and syntax checks before concluding an implementation task.
2. During bugfix or self-heal runs, reproduce failures first and never weaken or delete existing test assertions to force green builds.
3. Close HTTP servers/resources in `try/finally` blocks inside async tests so CI runners never hang.
