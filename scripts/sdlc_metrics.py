"""Emit OpenTelemetry JSONL traces and Playbook stage metrics summaries."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
