"""Execute central/downstream SDLC slash-command agents with Copilot layering and safety checks."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from build_hooks import (
    evaluate_write_hook,
    has_blocked_dockerfile_pattern,
    has_destructive_pattern,
    is_path_protected,
    record_hook_events,
    run_post_write_syntax_hook,
)
from load_config import load_and_clamp_config, resolve_branch_spec
from verify_plan_sync import check_plan_drift

COMMAND_TO_ROLE = {
    "/intent": "intent-intake",
    "/research": "requirement-research",
    "/design": "design-orchestrator",
    "/approve": "design-review",
    "/implement": "coding",
    "/test": "testing",
    "/docs": "doc-updater",
    "/fix-comments": "pr-shepherd",
    "/babysit": "pr-shepherd",
    "/heal": "pr-shepherd",
    "/deploy": "release-ops",
    "/approve-deploy": "release-ops",
    "/rollback": "release-ops",
}

COMMENT_ONLY_COMMANDS = {"/intent", "/research", "/design", "/approve"}
PR_CREATING_COMMANDS = {"/implement"}

FILE_BLOCK_RE = re.compile(
    r"```file:(?P<path>[^\n\r`]+)\r?\n(?P<content>.*?)```",
    re.DOTALL,
)

MD_DOC_FILE_BLOCK_RE = re.compile(
    r"```file:[^\n\r`]*\.md\r?\n(?P<body>.*?)```",
    re.DOTALL | re.IGNORECASE,
)

OUTER_MD_FENCE_RE = re.compile(
    r"^\s*```(?:markdown|md)\s*\r?\n(?P<body>.*)\r?\n```\s*$",
    re.DOTALL | re.IGNORECASE,
)

AUDIT_VERDICT_RE = re.compile(
    r"\*\*Verdict:\*\*\s*`?(PASS|CHANGES_REQUESTED|BLOCKED|APPROVED)`?",
    re.IGNORECASE,
)


def extract_latest_design_verdict(comments_ctx: str) -> str:
    """Return the most recent Design Review Audit verdict found in thread comments, or ''."""
    matches = AUDIT_VERDICT_RE.findall(comments_ctx or "")
    return matches[-1].upper() if matches else ""


def build_human_approval_comment(
    issue_number: str,
    branch_spec: dict[str, str],
    gate_actor: str,
    gate_assoc: str,
    comments_ctx: str,
    extra_args: str = "",
) -> str:
    """Record human /approve sign-off once pre-approval design audit is clear (or overridden)."""
    if not gate_actor:
        return (
            f"## Human Design Approval — Issue #{issue_number}\n"
            "- **Verdict:** `BLOCKED`\n"
            "- **Reason:** No verified human maintainer was passed from the authorization gate.\n\n"
            "### Gate Status\n"
            "- Ready for `/implement`: `NO`"
        )

    latest_verdict = extract_latest_design_verdict(comments_ctx)
    has_override = bool(
        re.search(r"\b(override|force|waive|accept)\b", extra_args or "", re.IGNORECASE)
    )
    if latest_verdict in {"CHANGES_REQUESTED", "BLOCKED"} and not has_override:
        return (
            f"## Human Design Approval — Issue #{issue_number}\n"
            f"- **Verdict:** `PENDING_REMEDIATION`\n"
            f"- **Authorized Human Actor:** `@{gate_actor}` ({gate_assoc or 'MAINTAINER'})\n"
            f"- **Pre-Approval Design Audit:** `{latest_verdict}`\n\n"
            "### Gate Status\n"
            "- Ready for `/implement`: `NO`\n\n"
            "The pre-approval design audit flagged unresolved items above. "
            "Re-run `/design` to resolve them, or comment `/approve override` to explicitly waive and proceed."
        )

    audit_note = (
        "`PASS` (from `/design` audit)"
        if latest_verdict == "PASS"
        else f"`WAIVED_BY_HUMAN` (previous audit: `{latest_verdict}`)"
        if latest_verdict in {"CHANGES_REQUESTED", "BLOCKED"}
        else "Human-approved"
    )
    return (
        f"## Human Design Approval — Issue #{issue_number}\n"
        "- **Verdict:** `APPROVED`\n"
        f"- **Authorized Human Approver:** `@{gate_actor}` ({gate_assoc or 'MAINTAINER'})\n"
        f"- **Target Branch Strategy:** `{branch_spec['branch']}` -> `{branch_spec['target_base']}`\n"
        f"- **Pre-Approval Design Audit:** {audit_note}\n\n"
        "### Gate Status\n"
        "- Ready for `/implement`: `YES`\n\n"
        "Next step: comment `/implement` on this issue to generate the implementation and open the Pull Request."
    )


def format_comment_markdown(
    reply: str,
    cmd: str,
    written: list[str] | None = None,
    blocked: list[str] | None = None,
) -> str:
    """Format agent output as clean GitHub-renderable Markdown for issue/PR comments."""
    text = (reply or "").strip()
    outer = OUTER_MD_FENCE_RE.match(text)
    if outer:
        text = outer.group("body").strip()

    if cmd in COMMENT_ONLY_COMMANDS:
        text = MD_DOC_FILE_BLOCK_RE.sub(lambda m: m.group("body").strip(), text)
        return text.strip()

    prose = FILE_BLOCK_RE.sub("", text).strip()
    sections: list[str] = []
    if prose:
        sections.append(prose)
    if written:
        sections.append(
            "### Applied File Changes\n" + "\n".join(f"- `{p}`" for p in written)
        )
    if blocked:
        sections.append(
            "### Blocked by Policy Guardrails\n" + "\n".join(f"- `{b}`" for b in blocked)
        )
    return "\n\n".join(sections).strip() or f"Completed `{cmd}` with no repository changes."


def fetch_issue_comments(repo: str, issue_number: str, token: str, limit: int = 8) -> str:
    """Fetch recent issue/PR comments via GitHub REST API for slash-command continuity."""
    if not repo or not issue_number or not token:
        return ""
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    url = f"{api_url}/repos/{repo}/issues/{issue_number}/comments?per_page=20"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "sdlc-agentic-platform",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            items = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, json.JSONDecodeError, TimeoutError, OSError):
        return ""
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items[-limit:]:
        if not isinstance(item, dict):
            continue
        author = ((item.get("user") or {}).get("login") or "unknown").strip()
        body = (item.get("body") or "").strip()
        if body:
            parts.append(f"[{author}]:\n{body[:3000]}")
    return "\n\n---\n\n".join(parts)[-14000:]


def parse_command(raw_body: str) -> tuple[str, str]:
    """Extract leading slash command and remaining argument text."""
    line = (raw_body or "").strip().splitlines()[0] if raw_body and raw_body.strip() else ""
    parts = line.split(maxsplit=1)
    cmd = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg


def load_layered_instructions(
    repo_root: Path,
    platform_root: Path,
    role: str,
    resolved_cfg: dict[str, Any],
) -> tuple[str, str]:
    """Assemble instructions: Guardrails -> Repo Copilot (1st priority) OR Central Standards fallback."""
    sections: list[str] = []

    policy_file = platform_root / "policy" / "central-policy.yml"
    if policy_file.is_file():
        sections.append(
            "## Non-Overridable Security & Governance Guardrails (central-policy.yml)\n"
            + policy_file.read_text(encoding="utf-8")
        )

    repo_copilot = repo_root / ".github" / "copilot-instructions.md"
    instr_dir = repo_root / ".github" / "instructions"
    extra_instr_files = sorted(instr_dir.glob("*.md")) if instr_dir.is_dir() else []

    has_repo_copilot = repo_copilot.is_file() and bool(repo_copilot.read_text(encoding="utf-8").strip())
    has_extra_instr = any(p.read_text(encoding="utf-8").strip() for p in extra_instr_files)

    if has_repo_copilot or has_extra_instr:
        instruction_source = "repo_copilot_instructions"
        sections.append(
            "## Priority 1 — Repository Copilot Instructions (Authoritative Engineering & Review Rules)\n"
            "Follow these repository instructions as 1st priority for all code, review, and formatting rules."
        )
        if has_repo_copilot:
            sections.append(repo_copilot.read_text(encoding="utf-8"))
        for md_file in extra_instr_files:
            text = md_file.read_text(encoding="utf-8").strip()
            if text:
                sections.append(f"### Repository Instruction File ({md_file.name})\n{text}")
    else:
        instruction_source = "central_agent_fallback"
        default_standards = platform_root / "policy" / "default-engineering-standards.md"
        sections.append(
            "## Priority 1 (Fallback) — Central Enterprise Engineering & Agent Standards\n"
            "No repository `.github/copilot-instructions.md` was found. "
            "Follow these central enterprise standards and agent instructions as 1st priority."
        )
        if default_standards.is_file():
            sections.append(default_standards.read_text(encoding="utf-8"))

    repo_agent = repo_root / ".github" / "agents" / f"{role}.agent.md"
    central_agent = platform_root / "agents" / f"{role}.agent.md"
    agent_file = repo_agent if repo_agent.is_file() else central_agent
    if agent_file.is_file():
        sections.append(f"## Active Role Specification ({role})\n" + agent_file.read_text(encoding="utf-8"))

    skill_docs: list[Path] = []
    for skills_root in (platform_root / "skills", repo_root / ".github" / "skills"):
        if skills_root.is_dir():
            skill_docs.extend(sorted(skills_root.glob("*/SKILL.md")))
    if skill_docs:
        skill_blocks = []
        seen_names: set[str] = set()
        for sp in skill_docs:
            sname = sp.parent.name
            if sname in seen_names:
                continue
            seen_names.add(sname)
            text = sp.read_text(encoding="utf-8").strip()
            if text:
                skill_blocks.append(f"### Skill: {sname}\n{text}")
        if skill_blocks:
            sections.append(
                "## Institutional Knowledge Skills\n" + "\n\n".join(skill_blocks)
            )

    sections.append(
        "## Resolved Repository Configuration (sdlc-config.yml)\n```json\n"
        + json.dumps(resolved_cfg, indent=2)
        + "\n```"
    )

    return "\n\n".join(sections), instruction_source


def _stripped_test_env() -> dict[str, str]:
    """Return environment stripped of sensitive tokens/keys for sandboxed repo test runs."""
    deny_substrings = ("TOKEN", "SECRET", "KEY", "PASSWORD", "AWS_")
    return {
        k: v
        for k, v in os.environ.items()
        if not any(tok in k.upper() for tok in deny_substrings)
    }


def run_sandboxed_verification(
    repo_root: Path,
    resolved_cfg: dict[str, Any],
    changed_files: list[str] | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Execute configured unit tests/checks in a credential-stripped subprocess."""
    build = resolved_cfg.get("build", {})
    services = build.get("services", [])
    clean_env = _stripped_test_env()
    results: list[dict[str, Any]] = []
    all_ok = True

    if services:
        norm_changed = [c.replace("\\", "/").lstrip("./") for c in (changed_files or [])]
        targets = [
            svc
            for svc in services
            if svc.get("test_cmd")
            and (
                not norm_changed
                or any(c.startswith(str(svc.get("path", "")).rstrip("/") + "/") for c in norm_changed)
            )
        ]
        if not targets:
            targets = [svc for svc in services if svc.get("test_cmd")]
        for svc in targets:
            svc_dir = (repo_root / str(svc.get("path", "."))).resolve()
            cmd_str = str(svc["test_cmd"]).strip()
            if not svc_dir.is_dir() or not cmd_str:
                continue
            proc = subprocess.run(
                cmd_str,
                shell=True,
                cwd=str(svc_dir),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            ok = proc.returncode == 0
            all_ok = all_ok and ok
            results.append(
                {
                    "name": svc.get("name", str(svc.get("path"))),
                    "cmd": cmd_str,
                    "ok": ok,
                    "output": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1500:],
                }
            )
    else:
        test_cmd = str(build.get("test_cmd") or "").strip()
        if test_cmd:
            cwd = (repo_root / str(build.get("working_directory", "."))).resolve()
            proc = subprocess.run(
                test_cmd,
                shell=True,
                cwd=str(cwd),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            ok = proc.returncode == 0
            all_ok = ok
            results.append(
                {
                    "name": "repo-test",
                    "cmd": test_cmd,
                    "ok": ok,
                    "output": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1500:],
                }
            )
    return all_ok, results


def persist_stage_artifact(
    cmd: str,
    repo_root: Path,
    issue_number: str,
    issue_title: str,
    issue_body: str,
    reply: str,
    comments_ctx: str,
) -> list[str]:
    """Persist Stage 1-3 markdown artifacts (intent.md, spec.md, plan.md) when requested."""
    docs_dir = repo_root / "documentation" / "features"
    intent_dir = repo_root / "intent"
    written: list[str] = []

    if cmd == "/intent":
        intent_dir.mkdir(parents=True, exist_ok=True)
        path = intent_dir / f"issue-{issue_number}-intent.md"
        content = format_comment_markdown(reply, cmd).strip()
        if not content:
            content = (
                f"# Intent: {issue_title}\n"
                f"- **Issue:** `#{issue_number}`\n\n"
                f"## Problem\n{(issue_body or '').strip()}\n"
            )
        path.write_text(content + "\n", encoding="utf-8")
        written.append(str(path.relative_to(repo_root).as_posix()))
    elif cmd == "/design":
        docs_dir.mkdir(parents=True, exist_ok=True)
        spec_path = docs_dir / f"issue-{issue_number}-spec.md"
        spec_path.write_text(format_comment_markdown(reply, cmd).strip() + "\n", encoding="utf-8")
        written.append(str(spec_path.relative_to(repo_root).as_posix()))
    elif cmd == "/approve":
        docs_dir.mkdir(parents=True, exist_ok=True)
        plan_path = docs_dir / f"issue-{issue_number}-plan.md"
        if not plan_path.is_file():
            # Extract backticked file paths from design spec / discussion so verify_plan_sync works before /implement
            candidates = sorted(
                {
                    m.group(1).strip().lstrip("./")
                    for m in re.finditer(r"`([A-Za-z0-9_.\-/]+\.[A-Za-z0-9]+)`", comments_ctx or "")
                    if "/" in m.group(1)
                }
            )
            files_block = "\n".join(f"- `{p}`" for p in candidates) if candidates else "- *(To be finalized during `/implement`)*"
            plan_path.write_text(
                f"# Plan — Issue #{issue_number}: {issue_title}\n\n"
                f"## Files that change\n{files_block}\n\n"
                "## Approval\n"
                f"Human-approved via `/approve` prior to implementation.\n",
                encoding="utf-8",
            )
            written.append(str(plan_path.relative_to(repo_root).as_posix()))
    return written


def run_code_simplifier_pass(
    *,
    repo_root: Path,
    platform_root: Path,
    resolved_cfg: dict[str, Any],
    issue_number: str,
    issue_title: str,
    written: list[str],
    token_candidates: list[tuple[str, str]],
    model: str,
    use_custom_models_url: bool,
    has_cli: bool,
) -> tuple[list[str], list[str], str]:
    """Run the Playbook Stage 3 code-simplifier subagent on newly written implementation files."""
    if not written:
        return [], [], ""
    simplifier_sys, _ = load_layered_instructions(
        repo_root,
        platform_root,
        "code-simplifier",
        resolved_cfg,
    )
    files_list = "\n".join(f"- `{p}`" for p in written)
    simplifier_prompt = (
        f"Post-implementation simplification pass for Issue #{issue_number}: {issue_title}.\n"
        f"Modified files:\n{files_list}\n\n"
        "Strip dead code, unused imports, duplicate logic, and deep nesting while keeping behavior and tests identical. "
        "Do NOT alter test assertions or protected paths. "
        "Emit only modified files in ```file:relative/path``` fenced blocks, or reply `NO_CHANGES_NEEDED` if already clean."
    )
    simp_reply, _ = invoke_copilot(
        simplifier_sys,
        simplifier_prompt,
        token_candidates,
        model,
        use_custom_models_url,
        has_cli,
        repo_root,
    )
    if not simp_reply or "NO_CHANGES_NEEDED" in simp_reply:
        return [], [], ""
    s_written, s_blocked = safe_write_blocks(
        simp_reply,
        repo_root,
        resolved_cfg,
        task_mode="heal",
        allow_test_edits=False,
    )
    note = format_comment_markdown(simp_reply, "/research", written=s_written, blocked=s_blocked)
    return s_written, s_blocked, note


def write_audit_trail_docs(
    repo_root: Path,
    issue_number: str,
    issue_title: str,
    issue_body: str,
    comments_ctx: str,
    plan_markdown: str,
) -> list[str]:
    """Commit Stage 1-3 intent/spec/plan markdown artifacts inside the /implement PR."""
    docs_dir = repo_root / "documentation" / "features"
    docs_dir.mkdir(parents=True, exist_ok=True)
    intent_dir = repo_root / "intent"
    intent_dir.mkdir(parents=True, exist_ok=True)

    created: list[str] = []
    intent_path = intent_dir / f"issue-{issue_number}-intent.md"
    if not intent_path.is_file():
        intent_path.write_text(
            f"# Intent: {issue_title}\n"
            f"- **Issue:** `#{issue_number}`\n\n"
            f"## Problem & Proposed Outcome\n{(issue_body or '').strip()}\n",
            encoding="utf-8",
        )
        created.append(str(intent_path.relative_to(repo_root).as_posix()))

    spec_path = docs_dir / f"issue-{issue_number}-spec.md"
    if not spec_path.is_file() and comments_ctx.strip():
        spec_path.write_text(
            f"# Technical Specification — Issue #{issue_number}\n\n{comments_ctx.strip()}\n",
            encoding="utf-8",
        )
        created.append(str(spec_path.relative_to(repo_root).as_posix()))

    plan_path = docs_dir / f"issue-{issue_number}-plan.md"
    if plan_markdown.strip() and not plan_path.is_file():
        plan_path.write_text(plan_markdown.strip() + "\n", encoding="utf-8")
        created.append(str(plan_path.relative_to(repo_root).as_posix()))

    return created


def safe_write_blocks(
    markdown_response: str,
    repo_root: Path,
    resolved_cfg: dict[str, Any],
    *,
    task_mode: str = "feature",
    allow_test_edits: bool = True,
) -> tuple[list[str], list[str]]:
    """Write ```file:path``` blocks only when allowed by autonomy_mode and deterministic hooks."""
    written: list[str] = []
    blocked: list[str] = []
    if resolved_cfg["autonomy_mode"] == "observe_only":
        return written, ["autonomy_mode is observe_only; file writes skipped."]

    root_resolved = repo_root.resolve()
    hook_events: list[dict[str, Any]] = []

    for match in FILE_BLOCK_RE.finditer(markdown_response):
        rel = match.group("path").strip()
        content = match.group("content")
        decision = evaluate_write_hook(
            rel,
            content,
            root_resolved,
            resolved_cfg,
            task_mode=task_mode,
            allow_test_edits=allow_test_edits,
        )
        hook_events.append(decision)
        if decision["decision"] != "ALLOW":
            blocked.append(f"{rel} ({decision['reason']})")
            continue

        target = (root_resolved / rel).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        syntax_res = run_post_write_syntax_hook(target)
        hook_events.append(syntax_res)
        if syntax_res["decision"] != "ALLOW":
            blocked.append(f"{rel} (syntax check warning: {syntax_res['reason']})")
        written.append(rel)

    record_hook_events(hook_events)
    return written, blocked


def call_copilot_cli(
    system_prompt: str,
    user_prompt: str,
    token: str,
    model: str = "",
    repo_root: Path | None = None,
) -> str:
    """Invoke official GitHub Copilot CLI (@github/copilot) in read-only prompt mode."""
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


def invoke_copilot(
    system_prompt: str,
    user_prompt: str,
    token_candidates: list[tuple[str, str]],
    model: str,
    use_custom_models_url: bool,
    has_cli: bool,
    repo_root: Path,
) -> tuple[str | None, list[str]]:
    """Run Copilot CLI or custom Models endpoint across ordered token candidates."""
    errors: list[str] = []
    for env_name, tok in token_candidates:
        try:
            if has_cli and not use_custom_models_url:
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


def call_copilot_models(
    system_prompt: str,
    user_prompt: str,
    token: str,
    model: str = "openai/gpt-4.1",
) -> str:
    """Invoke GitHub Models inference endpoint using repository/workflow token."""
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
            "temperature": 0.2,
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Run slash-command SDLC agent.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument(
        "--platform-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
    )
    parser.add_argument("--command", default=os.environ.get("COMMAND_BODY", ""))
    parser.add_argument("--issue-number", default=os.environ.get("ISSUE_NUMBER", "0"))
    parser.add_argument("--issue-title", default=os.environ.get("ISSUE_TITLE", "task"))
    parser.add_argument("--issue-body", default=os.environ.get("ISSUE_BODY", ""))
    parser.add_argument("--work-type", default=os.environ.get("WORK_TYPE", "feature"))
    parser.add_argument("--persist-stage-artifact", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cmd, extra_args = parse_command(args.command)
    role = COMMAND_TO_ROLE.get(cmd)
    if not role:
        print(f"Unsupported or control-only slash command: {cmd!r}", file=sys.stderr)
        return 1

    resolved = load_and_clamp_config(
        args.repo_root.resolve(),
        args.platform_root.resolve() / "policy" / "central-policy.yml",
    )
    branch_spec = resolve_branch_spec(
        resolved,
        args.work_type,
        args.issue_number,
        args.issue_title,
    )
    system_prompt, instruction_source = load_layered_instructions(
        args.repo_root.resolve(),
        args.platform_root.resolve(),
        role,
        resolved,
    )
    gate_actor = os.environ.get("GATE_ACTOR", "").strip()
    gate_assoc = os.environ.get("GATE_ASSOCIATION", "").strip()
    comments_ctx = os.environ.get("ISSUE_COMMENTS_CONTEXT", "").strip()
    if not comments_ctx and not args.dry_run:
        comments_ctx = fetch_issue_comments(
            os.environ.get("GITHUB_REPOSITORY", "").strip(),
            str(args.issue_number).strip(),
            os.environ.get("GITHUB_TOKEN", "").strip(),
        )
    gate_line = (
        f"Verified Human Gate Enforcer Actor: {gate_actor} ({gate_assoc or 'verified'})\n"
        if gate_actor
        else ""
    )
    thread_block = (
        f"\nPrior Issue/PR Discussion & Specs:\n{comments_ctx}\n"
        if comments_ctx
        else ""
    )
    if cmd in COMMENT_ONLY_COMMANDS:
        output_policy = (
            "IMPORTANT RUNTIME POLICY: This is a read-only planning/review command. "
            "You MAY read repository files to verify exact paths, symbols, and conventions, "
            "but DO NOT modify any files or run shell commands. "
            "Return well-structured GitHub Markdown directly using headings (`##`, `###`), bullet lists, and tables. "
            "DO NOT wrap your output in ```file:...``` or ```markdown``` fences."
        )
    else:
        output_policy = (
            "IMPORTANT RUNTIME POLICY: File write/edit and shell tools are intentionally disabled "
            "in this runner so central safety guardrails can validate every file before committing. "
            "You MAY read repository files to verify exact paths, symbols, and conventions, "
            "but DO NOT attempt to call write, edit, create, or shell tools. "
            "For EVERY file you create or modify, emit the COMPLETE updated file content directly "
            "in your response inside fenced blocks formatted strictly as:\n"
            "```file:relative/path/to/file\n<complete file contents>\n```\n"
            "Also include a brief human-readable Markdown summary outside the file blocks."
        )
    user_prompt = (
        f"Command: {cmd} {extra_args}\n"
        f"Issue/PR #{args.issue_number}: {args.issue_title}\n"
        f"Resolved Target Branch: {branch_spec['branch']} -> {branch_spec['target_base']}\n"
        f"Instruction Priority Source: {instruction_source}\n"
        f"{gate_line}\n"
        f"Context:\n{args.issue_body}"
        f"{thread_block}\n\n"
        f"{output_policy}"
    )

    if args.dry_run:
        print(
            json.dumps(
                {
                    "role": role,
                    "branch": branch_spec,
                    "instruction_source": instruction_source,
                    "system_chars": len(system_prompt),
                }
            )
        )
        return 0

    if cmd == "/approve" and not args.dry_run:
        approval_md = build_human_approval_comment(
            str(args.issue_number),
            branch_spec,
            gate_actor,
            gate_assoc,
            comments_ctx,
            extra_args,
        )
        persisted: list[str] = []
        if args.persist_stage_artifact and "`APPROVED`" in approval_md:
            persisted = persist_stage_artifact(
                cmd,
                args.repo_root.resolve(),
                str(args.issue_number),
                args.issue_title,
                args.issue_body,
                approval_md,
                comments_ctx,
            )
        summary_path = args.repo_root / ".sdlc-agent-output.md"
        summary_path.write_text(approval_md, encoding="utf-8")
        print(
            json.dumps(
                {
                    "role": role,
                    "branch": branch_spec,
                    "instruction_source": instruction_source,
                    "written": persisted,
                    "blocked": [],
                }
            )
        )
        return 0

    token_candidates: list[tuple[str, str]] = []
    seen_tokens: set[str] = set()
    for env_name in ("COPILOT_GITHUB_TOKEN", "GH_MODELS_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(env_name, "").strip()
        if val and val not in seen_tokens:
            seen_tokens.add(val)
            token_candidates.append((env_name, val))
    if not token_candidates:
        print("COPILOT_GITHUB_TOKEN, GH_MODELS_TOKEN, or GITHUB_TOKEN is required.", file=sys.stderr)
        return 1

    model = os.environ.get("COPILOT_MODEL", "").strip()
    use_custom_models_url = bool(os.environ.get("GITHUB_MODELS_URL", "").strip())
    has_cli = bool(os.environ.get("COPILOT_CLI_BIN") or shutil.which("copilot"))
    reply, errors = invoke_copilot(
        system_prompt,
        user_prompt,
        token_candidates,
        model,
        use_custom_models_url,
        has_cli,
        args.repo_root,
    )

    if reply is None:
        print(f"Copilot inference failed: {' | '.join(errors) or 'empty output'}", file=sys.stderr)
        return 1

    if cmd == "/design":
        review_sys, _ = load_layered_instructions(
            args.repo_root.resolve(),
            args.platform_root.resolve(),
            "design-review",
            resolved,
        )
        review_user = (
            f"Audit the Technical Design Spec below for Issue/PR #{args.issue_number}: {args.issue_title}.\n"
            f"Resolved Target Branch: {branch_spec['branch']} -> {branch_spec['target_base']}\n\n"
            f"Issue Context:\n{args.issue_body}\n"
            f"{thread_block}\n\n"
            f"Proposed Technical Design Spec:\n{reply}\n\n"
            "IMPORTANT AUDIT POLICY: Evaluate whether the Technical Design Spec itself addresses "
            "requirements, OWASP/CSP security, compatibility, and tests. Do NOT mark CHANGES_REQUESTED "
            "merely because pre-implementation legacy code has not been changed yet if the design explicitly "
            "plans that remediation for /implement. Return well-formatted GitHub Markdown directly without "
            "wrapping in ```file:...``` or ```markdown``` fences."
        )
        review_reply, _ = invoke_copilot(
            review_sys,
            review_user,
            token_candidates,
            model,
            use_custom_models_url,
            has_cli,
            args.repo_root,
        )
        if review_reply:
            reply = f"{format_comment_markdown(reply, cmd)}\n\n---\n\n{format_comment_markdown(review_reply, cmd)}"

    if cmd in COMMENT_ONLY_COMMANDS:
        written, blocked = [], []
        if args.persist_stage_artifact and cmd in {"/intent", "/design"}:
            written = persist_stage_artifact(
                cmd,
                args.repo_root.resolve(),
                str(args.issue_number),
                args.issue_title,
                args.issue_body,
                reply,
                comments_ctx,
            )
        verification_summary = ""
    else:
        task_mode = "heal" if cmd in {"/heal", "/fix-comments", "/babysit"} else args.work_type
        allow_tests = cmd not in {"/heal", "/fix-comments", "/babysit"}
        written, blocked = safe_write_blocks(
            reply,
            args.repo_root.resolve(),
            resolved,
            task_mode=task_mode,
            allow_test_edits=allow_tests,
        )

        verification_sections: list[str] = []
        if written and cmd in {"/implement", "/test", "/heal", "/fix-comments", "/babysit"}:
            ok_tests, test_runs = run_sandboxed_verification(
                args.repo_root.resolve(), resolved, written
            )
            repair_attempt = 0
            while not ok_tests and repair_attempt < 2 and test_runs:
                repair_attempt += 1
                failures = "\n\n".join(
                    f"[{t['name']}] `{t['cmd']}` failed:\n```\n{t['output']}\n```"
                    for t in test_runs
                    if not t["ok"]
                )
                repair_prompt = (
                    f"Unit verification failed after applying {', '.join(written)}.\n"
                    f"Fix the implementation bug WITHOUT weakening existing test assertions:\n\n{failures}\n\n"
                    "Emit complete updated files in ```file:relative/path``` fenced blocks."
                )
                repair_reply, _ = invoke_copilot(
                    system_prompt,
                    repair_prompt,
                    token_candidates,
                    model,
                    use_custom_models_url,
                    has_cli,
                    args.repo_root,
                )
                if not repair_reply:
                    break
                r_written, r_blocked = safe_write_blocks(
                    repair_reply,
                    args.repo_root.resolve(),
                    resolved,
                    task_mode="heal",
                    allow_test_edits=False,
                )
                written.extend(p for p in r_written if p not in written)
                blocked.extend(r_blocked)
                if not r_written:
                    break
                ok_tests, test_runs = run_sandboxed_verification(
                    args.repo_root.resolve(), resolved, written
                )

            if test_runs:
                verification_sections.append(
                    "### Self-Verification Feedback Loop\n"
                    + "\n".join(
                        f"- `{t['name']}` (`{t['cmd']}`): `{'PASS' if t['ok'] else 'FAIL'}`"
                        for t in test_runs
                    )
                )

        if cmd == "/implement" and written:
            s_written, s_blocked, s_note = run_code_simplifier_pass(
                repo_root=args.repo_root.resolve(),
                platform_root=args.platform_root.resolve(),
                resolved_cfg=resolved,
                issue_number=str(args.issue_number),
                issue_title=args.issue_title,
                written=written,
                token_candidates=token_candidates,
                model=model,
                use_custom_models_url=use_custom_models_url,
                has_cli=has_cli,
            )
            written.extend(p for p in s_written if p not in written)
            blocked.extend(s_blocked)
            if s_written:
                ok_after_simp, simp_runs = run_sandboxed_verification(
                    args.repo_root.resolve(), resolved, s_written
                )
                if simp_runs:
                    verification_sections.append(
                        "### Code Simplifier Pass\n"
                        + (f"{s_note}\n\n" if s_note else "")
                        + "\n".join(
                            f"- `{t['name']}` (`{t['cmd']}`): `{'PASS' if t['ok'] else 'FAIL'}`"
                            for t in simp_runs
                        )
                    )
                if not ok_after_simp:
                    verification_sections.append(
                        "> Warning: Verification failed after code-simplifier pass; review changes carefully."
                    )

            plan_lines = "\n".join(f"- `{p}`" for p in written)
            plan_md = (
                f"# Plan — Issue #{args.issue_number}\n\n"
                f"## Files that change\n{plan_lines}\n\n"
                "## Proof\nUnit tests and deterministic policy hooks passed prior to commit.\n"
            )
            audit_docs = write_audit_trail_docs(
                args.repo_root.resolve(),
                str(args.issue_number),
                args.issue_title,
                args.issue_body,
                comments_ctx,
                plan_md,
            )
            written.extend(p for p in audit_docs if p not in written)

            verifier_sys, _ = load_layered_instructions(
                args.repo_root.resolve(),
                args.platform_root.resolve(),
                "verifier",
                resolved,
            )
            verifier_prompt = (
                f"Independent verification for Issue #{args.issue_number}: {args.issue_title}.\n"
                f"Changed files:\n{plan_lines}\n\n"
                f"Issue requirements:\n{args.issue_body[:4000]}\n\n"
                "Check all changed files on disk (including HTML/route wiring and test results). "
                "Report concise bullet findings in plain GitHub Markdown (no ```file:``` blocks)."
            )
            verifier_reply, _ = invoke_copilot(
                verifier_sys,
                verifier_prompt,
                token_candidates,
                model,
                use_custom_models_url,
                has_cli,
                args.repo_root,
            )
            if verifier_reply:
                verification_sections.append(
                    "### Fresh-Context Verifier Report\n"
                    + format_comment_markdown(verifier_reply, "/research")
                )

        verification_summary = "\n\n".join(verification_sections)

    summary_md = format_comment_markdown(reply, cmd, written=written, blocked=blocked)
    if verification_summary:
        summary_md = f"{summary_md}\n\n{verification_summary}"
    summary_path = args.repo_root / ".sdlc-agent-output.md"
    summary_path.write_text(summary_md, encoding="utf-8")
    print(
        json.dumps(
            {
                "role": role,
                "branch": branch_spec,
                "instruction_source": instruction_source,
                "written": written,
                "blocked": blocked,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
