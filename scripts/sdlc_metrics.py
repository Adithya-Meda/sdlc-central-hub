"""Emit OpenTelemetry JSONL traces and Playbook stage metrics summaries."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _git_first_timestamp(repo_root: Path, path_glob: str) -> int | None:
    """Return earliest commit UNIX timestamp for files matching path_glob, or None."""
    if not (repo_root / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "log", "--reverse", "--format=%ct", "--", path_glob],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip().isdigit()]
    return int(lines[0]) if lines else None


def collect_git_lifecycle_metrics(repo_root: Path) -> dict[str, Any]:
    """Compute Playbook leading/lagging lifecycle indicators from git commit history."""
    if not (repo_root / ".git").exists():
        return {"intent_to_spec_hours": None, "spec_to_plan_hours": None, "recent_commits_30d": 0}

    t_intent = _git_first_timestamp(repo_root, "intent/*.md")
    t_spec = _git_first_timestamp(repo_root, "documentation/features/*-spec.md")
    t_plan = _git_first_timestamp(repo_root, "documentation/features/*-plan.md")

    intent_to_spec = round((t_spec - t_intent) / 3600.0, 2) if (t_intent and t_spec and t_spec >= t_intent) else None
    spec_to_plan = round((t_plan - t_spec) / 3600.0, 2) if (t_spec and t_plan and t_plan >= t_spec) else None

    count_proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-list", "--count", "--since=30.days", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    recent_commits = int(count_proc.stdout.strip()) if count_proc.stdout.strip().isdigit() else 0
    return {
        "intent_to_spec_hours": intent_to_spec,
        "spec_to_plan_hours": spec_to_plan,
        "recent_commits_30d": recent_commits,
    }


def build_sdlc_metrics_summary(
    *,
    repo_root: Path,
    hook_log: Path | None = None,
    eval_report: Path | None = None,
    band_report: Path | None = None,
) -> dict[str, Any]:
    """Aggregate leading and lagging SDLC indicators across all 6 stages."""
    intents = sorted((repo_root / "intent").glob("*.md")) if (repo_root / "intent").is_dir() else []
    specs = (
        sorted((repo_root / "documentation" / "features").glob("*-spec.md"))
        + sorted((repo_root / "documentation" / "features").glob("*-design.md"))
    )
    plans = sorted((repo_root / "documentation" / "features").glob("*-plan.md"))
    lessons = sorted((repo_root / "lessons").glob("*.md")) if (repo_root / "lessons").is_dir() else []

    hook_allow = 0
    hook_block = 0
    if hook_log and hook_log.is_file():
        for line in hook_log.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
                if ev.get("decision") == "ALLOW":
                    hook_allow += 1
                elif ev.get("decision") == "BLOCK":
                    hook_block += 1
            except json.JSONDecodeError:
                continue

    eval_summary: dict[str, Any] = {}
    if eval_report and eval_report.is_file():
        eval_summary = json.loads(eval_report.read_text(encoding="utf-8"))

    band_summary: dict[str, Any] = {}
    if band_report and band_report.is_file():
        band_summary = json.loads(band_report.read_text(encoding="utf-8"))

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "artifacts": {
            "intent_count": len(intents),
            "spec_count": len(specs),
            "plan_count": len(plans),
            "lesson_count": len(lessons),
        },
        "lifecycle": collect_git_lifecycle_metrics(repo_root),
        "hooks": {
            "allow_count": hook_allow,
            "block_count": hook_block,
        },
        "evals": {
            "total": eval_summary.get("total", 0),
            "passed": eval_summary.get("passed", 0),
            "pass_rate": eval_summary.get("pass_rate", None),
        },
        "telemetry_bands": {
            "highest_tier": band_summary.get("highest_tier", "normal"),
        },
    }


def export_otlp_metrics(summary: dict[str, Any], endpoint: str) -> dict[str, Any]:
    """Export Playbook SDLC metrics as OTLP/HTTP JSON when OTEL_EXPORTER_OTLP_ENDPOINT is set."""
    if not endpoint:
        return {"exported": False, "reason": "no OTLP endpoint configured"}
    now_ns = str(int(datetime.now(timezone.utc).timestamp() * 1_000_000_000))
    gauges = [
        ("sdlc.artifacts.intents", summary["artifacts"]["intent_count"]),
        ("sdlc.artifacts.specs", summary["artifacts"]["spec_count"]),
        ("sdlc.artifacts.plans", summary["artifacts"]["plan_count"]),
        ("sdlc.artifacts.lessons", summary["artifacts"]["lesson_count"]),
        ("sdlc.hooks.allow", summary["hooks"]["allow_count"]),
        ("sdlc.hooks.block", summary["hooks"]["block_count"]),
    ]
    if summary["evals"].get("pass_rate") is not None:
        gauges.append(("sdlc.evals.pass_rate", summary["evals"]["pass_rate"]))
    payload = {
        "resourceMetrics": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "sdlc-central-hub"}}]},
                "scopeMetrics": [
                    {
                        "scope": {"name": "sdlc.playbook.metrics", "version": "1.0.0"},
                        "metrics": [
                            {
                                "name": name,
                                "gauge": {
                                    "dataPoints": [{"timeUnixNano": now_ns, "asDouble": float(val)}]
                                },
                            }
                            for name, val in gauges
                        ],
                    }
                ],
            }
        ]
    }
    url = endpoint.rstrip("/")
    if not url.endswith("/v1/metrics"):
        url = f"{url}/v1/metrics"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "sdlc-metrics-otlp"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return {"exported": 200 <= resp.status < 300, "status": resp.status, "url": url}
    except (urllib.error.URLError, OSError) as exc:
        return {"exported": False, "reason": str(exc), "url": url}


def append_otel_jsonl(summary: dict[str, Any], out_path: Path) -> None:
    """Append a structured OpenTelemetry-aligned metric event to metrics/sdlc-otel.jsonl."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": "sdlc.playbook.metrics.v1",
        "ts": summary["timestamp"],
        "attributes": summary,
    }
    with out_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate SDLC Playbook metrics and OTel log.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--hook-log", type=Path, default=None)
    parser.add_argument("--eval-report", type=Path, default=None)
    parser.add_argument("--band-report", type=Path, default=None)
    parser.add_argument("--otel-out", type=Path, default=None)
    args = parser.parse_args()

    summary = build_sdlc_metrics_summary(
        repo_root=args.repo_root.resolve(),
        hook_log=args.hook_log,
        eval_report=args.eval_report,
        band_report=args.band_report,
    )
    if args.otel_out:
        append_otel_jsonl(summary, args.otel_out)
    otlp_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if otlp_endpoint:
        summary["otlp_export"] = export_otlp_metrics(summary, otlp_endpoint)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
