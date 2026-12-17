---
name: secure-api-review
description: Apply OWASP Top 10, input validation, size limits, and structured error handling when adding or editing API endpoints.
---

# Secure API Review Standard

When creating or modifying HTTP endpoints:
1. Validate JSON object shapes strictly; reject arrays, null, malformed payloads, and control characters (`400`).
2. Enforce explicit request size ceilings (`413` before processing oversized payloads).
3. Emit sanitized `{ error, requestId }` responses—never expose stack traces, credentials, or internal upstream URLs.
4. Set baseline security headers (`X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, explicit CORS preflight).
