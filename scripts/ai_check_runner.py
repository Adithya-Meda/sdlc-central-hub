"""Shared GitHub Copilot AI inference and strict JSON verdict runner for SDLC checks."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\r?\n(?P<body>\{.*?\})\s*\r?\n```", re.DOTALL | re.IGNORECASE)


def get_copilot_token_candidates(*, allow_github_token: bool = False) -> list[tuple[str, str]]:
    """Return ordered Copilot/Models tokens; exclude default GITHUB_TOKEN unless explicitly opted in."""
    names = ["COPILOT_GITHUB_TOKEN", "GH_MODELS_TOKEN"]
    if allow_github_token or os.environ.get("SDLC_ALLOW_GITHUB_TOKEN_AI", "") == "1":
        names.append("GITHUB_TOKEN")

    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name in names:
        val = os.environ.get(name, "").strip()
        if val and val not in seen:
            seen.add(val)
            candidates.append((name, val))
    return candidates


def require_copilot_tokens(*, allow_github_token: bool = False) -> list[tuple[str, str]]:
    """Fail fast when no Copilot-capable token is configured."""
    tokens = get_copilot_token_candidates(allow_github_token=allow_github_token)
    if not tokens:
        raise RuntimeError(
            "Missing required AI secret: set COPILOT_GITHUB_TOKEN (or GH_MODELS_TOKEN) to run Copilot AI checks."
        )
    return tokens


def call_copilot_cli(
    system_prompt: str,
    user_prompt: str,
    token: str,
    model: str = "",
    repo_root: Path | None = None,
) -> str:
    """Invoke official GitHub Copilot CLI (@github/copilot) in non-interactive read-only prompt mode."""
    copilot_bin = os.environ.get("COPILOT_CLI_BIN") or shutil.which("copilot")
    if not copilot_bin:
        raise FileNotFoundError("copilot CLI not found in PATH")

    cli_model = model.split("/", 1)[1] if "/" in model else model
    combined_prompt = (
        f"System Instructions:\n{system_prompt}\n\n---\n\nUser Task:\n{user_prompt}"
    )
    cmd = [
        copilot_bin,
        "-p",
        combined_prompt,
        "-s",
        "--no-ask-user",
        "--disable-builtin-mcps",
        "--allow-all-tools",
        "--deny-tool",
        "write",
        "--deny-tool",
        "shell",
    ]
    if cli_model and cli_model != "auto":
        cmd.extend(["--model", cli_model])
    if repo_root is not None:
        cmd.extend(["--add-dir", str(repo_root.resolve())])

    env = os.environ.copy()
    env["COPILOT_GITHUB_TOKEN"] = token
    proc = subprocess.run(
        cmd,
        cwd=str(repo_root.resolve()) if repo_root is not None else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=240,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:500]
        raise RuntimeError(f"copilot CLI exited {proc.returncode}: {detail}")
    return proc.stdout.strip()


def call_copilot_models(
    system_prompt: str,
    user_prompt: str,
    token: str,
    model: str = "openai/gpt-4.1",
) -> str:
    """Invoke GitHub Models inference endpoint using Copilot/Models token."""
    endpoint = os.environ.get(
        "GITHUB_MODELS_URL",
        "https://models.github.ai/inference/chat/completions",
    )
    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "sdlc-agentic-platform",
        },
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Invalid JSON from {endpoint} (HTTP {resp.status}): {raw[:300]!r}"
            ) from exc
    return body["choices"][0]["message"]["content"]


def invoke_copilot(
    system_prompt: str,
    user_prompt: str,
    token_candidates: list[tuple[str, str]],
    model: str,
    use_custom_models_url: bool,
    has_cli: bool,
    repo_root: Path | None = None,
) -> tuple[str | None, list[str]]:
    """Run Copilot CLI or GitHub Models endpoint across ordered token candidates."""
    errors: list[str] = []
    for env_name, tok in token_candidates:
        try:
            if has_cli and not use_custom_models_url and env_name == "COPILOT_GITHUB_TOKEN":
                reply = call_copilot_cli(
                    system_prompt,
                    user_prompt,
                    tok,
                    model=model,
                    repo_root=repo_root,
                )
            else:
                reply = call_copilot_models(
                    system_prompt,
                    user_prompt,
                    tok,
                    model=model or "openai/gpt-4.1",
                )
            if reply and reply.strip():
                return reply, errors
            errors.append(f"{env_name}: empty output")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:500]
            errors.append(f"{env_name}: HTTP {exc.code} {err_body}")
        except (
            FileNotFoundError,
            subprocess.SubprocessError,
            urllib.error.URLError,
            RuntimeError,
            KeyError,
            IndexError,
            json.JSONDecodeError,
        ) as exc:
            errors.append(f"{env_name}: {exc}")
    return None, errors


def parse_json_object(raw_text: str) -> dict[str, Any]:
    """Extract and parse a JSON object from raw AI output."""
    text = (raw_text or "").strip()
    fence = JSON_FENCE_RE.search(text)
    if fence:
        text = fence.group("body").strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Copilot AI check must return a JSON object.")
    return parsed


def run_copilot_json_check(
    *,
    check_name: str,
    instructions: str,
    payload: dict[str, Any],
    required_keys: tuple[str, ...] = (),
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Execute a mandatory GitHub Copilot AI check and return validated JSON verdict."""
    tokens = require_copilot_tokens()
    model = os.environ.get("COPILOT_MODEL", "").strip()
    use_custom_models_url = bool(os.environ.get("GITHUB_MODELS_URL", "").strip())
    has_cli = bool(os.environ.get("COPILOT_CLI_BIN") or shutil.which("copilot"))

    system_prompt = (
        f"You are the GitHub Copilot SDLC AI Check engine executing `{check_name}`.\n"
        "Strictly evaluate the input against the provided rules and repository context.\n"
        "Return ONLY a single valid JSON object with no extra prose outside JSON.\n"
        f"{instructions}"
    )
    user_prompt = json.dumps(payload, indent=2, ensure_ascii=False)
    reply, errors = invoke_copilot(
        system_prompt,
        user_prompt,
        tokens,
        model,
        use_custom_models_url,
        has_cli,
        repo_root,
    )
    if reply is None:
        raise RuntimeError(
            f"Copilot AI check `{check_name}` failed: {' | '.join(errors) or 'empty output'}"
        )

    verdict = parse_json_object(reply)
    missing = [k for k in required_keys if k not in verdict]
    if missing:
        raise ValueError(
            f"Copilot AI check `{check_name}` missing required keys {missing}: {verdict}"
        )
    return verdict
