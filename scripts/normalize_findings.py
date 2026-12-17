"""Normalize SARIF and scanner JSON reports into findings-summary.json."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SEVERITY_ORDER = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}

SARIF_LEVEL_TO_SEVERITY = {
    "note": "LOW",
    "warning": "MEDIUM",
    "error": "HIGH",
}


def _map_sarif_severity(result: dict[str, Any], rule_meta: dict[str, Any]) -> str:
    props = result.get("properties") or {}
    rule_props = rule_meta.get("properties") or {}
    raw_sev = (
        props.get("security-severity")
        or rule_props.get("security-severity")
        or props.get("severity")
        or result.get("level", "warning")
    )
    if isinstance(raw_sev, (int, float)) or (
        isinstance(raw_sev, str) and raw_sev.replace(".", "", 1).isdigit()
    ):
        score = float(raw_sev)
        if score >= 9.0:
            return "CRITICAL"
        if score >= 7.0:
            return "HIGH"
        if score >= 4.0:
            return "MEDIUM"
        return "LOW"
    text = str(raw_sev).strip().upper()
    if text in SEVERITY_ORDER:
        return text
    return SARIF_LEVEL_TO_SEVERITY.get(str(raw_sev).lower(), "MEDIUM")


def parse_sarif_file(path: Path, threshold: str) -> list[dict[str, Any]]:
    """Extract normalized findings from a SARIF 2.1.0 report."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    findings: list[dict[str, Any]] = []
    min_rank = SEVERITY_ORDER.get(threshold.upper(), 3)

    for run in payload.get("runs", []):
        driver = run.get("tool", {}).get("driver", {})
        tool_name = driver.get("name", path.stem)
        rules = {r.get("id"): r for r in driver.get("rules", []) if r.get("id")}

        for result in run.get("results", []):
            rule_id = result.get("ruleId", "unknown")
            rule_meta = rules.get(rule_id, {})
            severity = _map_sarif_severity(result, rule_meta)
            loc = (result.get("locations") or [{}])[0].get("physicalLocation", {})
            artifact = loc.get("artifactLocation", {}).get("uri", "")
            line = loc.get("region", {}).get("startLine", 0)
            findings.append(
                {
                    "tool": tool_name,
                    "rule_id": rule_id,
                    "severity": severity,
                    "blocking": SEVERITY_ORDER[severity] >= min_rank,
                    "file": artifact,
                    "line": line,
                    "message": result.get("message", {}).get("text", "")[:400],
                }
            )
    return findings


def parse_sonar_file(path: Path, threshold: str) -> list[dict[str, Any]]:
    """Extract normalized findings from a SonarQube issues JSON export."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    sonar_map = {
        "INFO": "LOW",
        "MINOR": "LOW",
        "MAJOR": "MEDIUM",
        "CRITICAL": "HIGH",
        "BLOCKER": "CRITICAL",
    }
    min_rank = SEVERITY_ORDER.get(threshold.upper(), 3)
    findings: list[dict[str, Any]] = []
    for issue in payload.get("issues", []):
        sev = sonar_map.get(str(issue.get("severity", "MAJOR")).upper(), "MEDIUM")
        findings.append(
            {
                "tool": "SonarQube",
                "rule_id": issue.get("rule", "unknown"),
                "severity": sev,
                "blocking": SEVERITY_ORDER[sev] >= min_rank,
                "file": issue.get("component", ""),
                "line": issue.get("line", 0),
                "message": str(issue.get("message", ""))[:400],
            }
        )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Normalize SARIF/Sonar findings.")
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fail-on-severity", default="HIGH")
    args = parser.parse_args()

    all_findings: list[dict[str, Any]] = []
    if args.input_dir.is_dir():
        for sarif_file in sorted(args.input_dir.rglob("*.sarif*")):
            all_findings.extend(parse_sarif_file(sarif_file, args.fail_on_severity))
        for sonar_file in sorted(args.input_dir.rglob("*sonar*.json")):
            all_findings.extend(parse_sonar_file(sonar_file, args.fail_on_severity))

    blocking_count = sum(1 for item in all_findings if item["blocking"])
    summary = {
        "total": len(all_findings),
        "blocking": blocking_count,
        "fail_on_severity": args.fail_on_severity.upper(),
        "findings": all_findings[:200],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({"total": summary["total"], "blocking": blocking_count}))
    return 1 if blocking_count > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
