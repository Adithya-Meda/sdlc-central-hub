"""Extensible Copilot AI scenario router and multi-team alert dispatcher."""

from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from ai_check_runner import run_copilot_json_check
from chatops_responder import post_slack_reply
from load_config import load_and_clamp_config

VALID_ACTIONS = {
    "auto_fix_loop",
    "rerun_workflow",
    "escalate_only",
    "rollback_and_escalate",
    "open_intent_pr",
}


def load_triage_playbooks(repo_root: Path, platform_root: Path) -> dict[str, Any]:
    """Merge central policy/triage-playbooks.yml with optional repo .github/triage-playbooks.yml."""
    central_path = platform_root / "policy" / "triage-playbooks.yml"
    repo_path = repo_root / ".github" / "triage-playbooks.yml"

    central = yaml.safe_load(central_path.read_text(encoding="utf-8")) if central_path.is_file() else {}
    override = yaml.safe_load(repo_path.read_text(encoding="utf-8")) if repo_path.is_file() else {}
    central = central or {}
    override = override or {}

    targets: dict[str, Any] = dict(central.get("routing_targets") or {})
    for target_name, target_cfg in (override.get("routing_targets") or {}).items():
        merged_target = dict(targets.get(target_name) or {})
        merged_target.update(target_cfg or {})
        targets[target_name] = merged_target

    scenario_map: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
    for item in central.get("scenarios") or []:
        sid = str(item.get("id", "")).strip()
        if sid:
            scenario_map[sid] = dict(item)
            ordered_ids.append(sid)

    for item in override.get("scenarios") or []:
        sid = str(item.get("id", "")).strip()
        if not sid:
            continue
        if sid in scenario_map:
            merged = dict(scenario_map[sid])
            merged.update(item)
            scenario_map[sid] = merged
        else:
            scenario_map[sid] = dict(item)
            ordered_ids.append(sid)

    return {
        "routing_targets": targets,
        "scenarios": [scenario_map[sid] for sid in ordered_ids],
    }


def classify_failure_with_ai(
    *,
    playbooks: dict[str, Any],
    signal_summary: str,
    findings: list[dict[str, Any]] | None = None,
    heal_attempts_used: int = 0,
    max_heal_attempts: int = 3,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Use Copilot AI to match any failure/CVE signal to an extensible playbook scenario."""
    scenarios = playbooks.get("scenarios") or []
    scenario_by_id = {str(s["id"]): s for s in scenarios if s.get("id")}

    verdict = run_copilot_json_check(
        check_name="autonomous-triage-router",
        instructions=(
            "Return JSON: {\"scenario_id\": \"<one of scenarios[].id>\", "
            "\"action\": \"auto_fix_loop\"|\"rerun_workflow\"|\"escalate_only\"|\"rollback_and_escalate\"|\"open_intent_pr\", "
            "\"root_cause\": \"<concise root cause>\", "
            "\"fix_instructions\": \"<concrete instructions for /heal if auto_fix_loop else empty>\", "
            "\"escalation_message\": \"<plain-English alert explaining whether this is code, CVE, infra, DB, vendor, or secret and exact team checks>\"}.\n"
            "Rules:\n"
            "1. Match the failure logs and security findings against the configured `scenarios` descriptions.\n"
            "2. Use the matched scenario's `action` UNLESS `heal_attempts_used >= min(max_heal_attempts, scenario.max_attempts)` — in that case set action=`escalate_only`.\n"
            "3. Never attempt `auto_fix_loop` on infra, DB lock, vendor outage, or secret leaks — always escalate those cleanly to the scenario's `notify_target`."
        ),
        payload={
            "scenarios": scenarios,
            "heal_attempts_used": heal_attempts_used,
            "max_heal_attempts": max_heal_attempts,
            "findings": (findings or [])[:30],
            "signal_summary": signal_summary[-12000:],
        },
        required_keys=("scenario_id", "action", "root_cause", "escalation_message"),
        repo_root=repo_root,
    )

    scenario_id = str(verdict["scenario_id"]).strip()
    scenario = scenario_by_id.get(scenario_id) or {}
    action = str(verdict["action"]).strip()
    if action not in VALID_ACTIONS:
        raise ValueError(f"Invalid AI triage action: {action!r}")

    scenario_cap = int(scenario.get("max_attempts", max_heal_attempts))
    if action == "auto_fix_loop" and heal_attempts_used >= min(max_heal_attempts, scenario_cap):
        action = "escalate_only"

    notify_target = str(scenario.get("notify_target", "app-owners"))
    target_cfg = (playbooks.get("routing_targets") or {}).get(notify_target) or {}

    return {
        "scenario_id": scenario_id,
        "action": action,
        "root_cause": str(verdict["root_cause"]).strip(),
        "fix_instructions": str(verdict.get("fix_instructions", "")).strip(),
        "escalation_message": str(verdict["escalation_message"]).strip(),
        "notify_target": notify_target,
        "github_mentions": list(target_cfg.get("github_mentions") or []),
        "slack_channel_env": str(target_cfg.get("slack_channel_env") or "SLACK_CHANNEL_ID"),
        "apply_labels": list(scenario.get("apply_labels") or []),
        "runbook_hints": list(scenario.get("runbook_hints") or []),
    }


def format_escalation_markdown(decision: dict[str, Any], workflow_url: str = "") -> str:
    """Format a clear human-readable escalation alert with team mentions and runbook hints."""
    mentions = " ".join(decision.get("github_mentions") or []) or f"@{decision['notify_target']}"
    hints = "\n".join(f"- {h}" for h in (decision.get("runbook_hints") or [])) or "- Check workflow logs."
    ref_line = f"\n- **Run / Context:** {workflow_url}" if workflow_url else ""
    return (
        f"## Autonomous Triage Alert — `{decision['scenario_id']}`\n"
        f"- **Action:** `{decision['action']}`\n"
        f"- **Assigned Team:** `{decision['notify_target']}` ({mentions})\n"
        f"- **Root Cause:** {decision['root_cause']}{ref_line}\n\n"
        f"### What Happened\n{decision['escalation_message']}\n\n"
        f"### Recommended Checks\n{hints}\n"
    )


def post_generic_webhook(webhook_url: str, title: str, text: str) -> dict[str, Any]:
    """Send alert payload to an optional generic webhook (Teams/Slack/PagerDuty bridge)."""
    if not webhook_url:
        return {"sent": False, "reason": "webhook URL not configured"}
    payload = json.dumps({"title": title, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "sdlc-triage-router"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return {"sent": 200 <= resp.status < 300, "status": resp.status}
    except (urllib.error.URLError, OSError) as exc:
        return {"sent": False, "reason": str(exc)}


def dispatch_escalation_alert(decision: dict[str, Any], workflow_url: str = "") -> dict[str, Any]:
    """Send escalation alerts to Slack and/or generic webhook when configured."""
    markdown = format_escalation_markdown(decision, workflow_url=workflow_url)
    results: dict[str, Any] = {"markdown": markdown}

    slack_token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    channel_env = decision.get("slack_channel_env") or "SLACK_CHANNEL_ID"
    channel_id = os.environ.get(channel_env, "").strip() or os.environ.get("SLACK_CHANNEL_ID", "").strip()
    if slack_token and channel_id:
        results["slack"] = post_slack_reply(
            slack_token=slack_token,
            channel_id=channel_id,
            text=markdown,
        )

    webhook_url = os.environ.get("ALERT_WEBHOOK_URL", "").strip()
    if webhook_url:
        results["webhook"] = post_generic_webhook(
            webhook_url,
            f"SDLC Triage Alert: {decision['scenario_id']}",
            markdown,
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Run extensible Copilot AI SDLC triage router.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument(
        "--platform-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
    )
    parser.add_argument("--signal-file", type=Path, default=None)
    parser.add_argument("--findings-file", type=Path, default=None)
    parser.add_argument("--heal-attempts", type=int, default=0)
    parser.add_argument("--workflow-url", default="")
    parser.add_argument("--send-alerts", action="store_true")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    repo_root = args.repo_root.resolve()
    platform_root = args.platform_root.resolve()
    cfg = load_and_clamp_config(repo_root, platform_root / "policy" / "central-policy.yml")
    max_heal = int(cfg.get("guardrails", {}).get("max_heal_attempts", 3))
    playbooks = load_triage_playbooks(repo_root, platform_root)

    signal_summary = (
        args.signal_file.read_text(encoding="utf-8", errors="replace")
        if args.signal_file and args.signal_file.is_file()
        else os.environ.get("TRIAGE_SIGNAL", "No signal text provided.")
    )
    findings: list[dict[str, Any]] = []
    if args.findings_file and args.findings_file.is_file():
        data = json.loads(args.findings_file.read_text(encoding="utf-8"))
        findings = list(data.get("findings") or [])

    decision = classify_failure_with_ai(
        playbooks=playbooks,
        signal_summary=signal_summary,
        findings=findings,
        heal_attempts_used=args.heal_attempts,
        max_heal_attempts=max_heal,
        repo_root=repo_root,
    )
    if args.send_alerts and decision["action"] in {"escalate_only", "rollback_and_escalate"}:
        decision["alerts"] = dispatch_escalation_alert(decision, workflow_url=args.workflow_url)
    else:
        decision["escalation_markdown"] = format_escalation_markdown(
            decision, workflow_url=args.workflow_url
        )

    rendered = json.dumps(decision, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
