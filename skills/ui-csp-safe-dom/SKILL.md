---
name: ui-csp-safe-dom
description: Enforce strict Content Security Policy compliance, XSS-free DOM updates, and HTML/asset wiring whenever modifying frontend UI files.
---

# Strict CSP & Safe DOM Standard

1. Never use `innerHTML` with API/user strings—always build elements via `document.createElement`, `textContent`, and `replaceChildren()`.
2. Never add inline `<script>`, inline `onclick`/`onload` handlers, or new inline `style="..."` attributes under `'self'` CSP.
3. Never store secrets or raw uploaded image blobs in `localStorage` or `sessionStorage`.
4. Whenever creating new modular `.js` or `.css` files, always wire `<link>` and `<script>` tags in `index.html` and verify they load cleanly.
