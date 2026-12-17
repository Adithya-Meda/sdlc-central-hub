# Repository Engineering Memory (`.github/copilot-instructions.md`)

## Commands
- Unit tests: run `npm test` inside each service directory (`analyze-api`, `advisor-service`, `vision-service`).
- Syntax check: `node --check <file.js>`.
- Containers: build via service `Dockerfile` (`non-root`, digest-pinned base image).

## Architecture & Conventions
- Keep services isolated: `web-ui` (Nginx `:8080`) proxies `/api/*` relative requests to `analyze-api`, which orchestrates `vision-service` and `advisor-service`.
- Always return `{ error, requestId }` on gateway errors with `securityHeaders()` (`nosniff`, `no-store`).
- Use `document.createElement`, `textContent`, and `replaceChildren()` instead of `innerHTML` in UI code.

## Things AI Gets Wrong
- Do not create `lookup.js`/`lookup.css` or any new frontend asset without wiring `<link>` / `<script>` inside `services/web-ui/src/index.html`.
- Do not log `err.message` or internal service URLs in client responses.
- Do not edit files in `.github/workflows/`, `.github/CODEOWNERS`, or `.github/sdlc-config.yml`.
- Never alter existing test assertions when fixing a CI failure unless explicitly instructed.
