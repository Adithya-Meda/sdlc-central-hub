"""Copilot AI-powered normalization and risk classification for SARIF and SonarQube findings."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from ai_check_runner import run_copilot_json_check


def _classify_findings_with_ai(
    raw_items: list[dict[str, Any]],
    threshold: str,
) -> list[dict[str, Any]]:
    """Use GitHub Copilot AI to classify normalized security/quality findings and blocking status."""
    if not raw_items:
        return []
    verdict = run_copilot_json_check(
        check_name="findings-triage",
        instructions=(
            "Return JSON: {\"findings\": [{\"tool\": \"...\", \"rule_id\": \"...\", \"severity\": \"LOW\"|\"MEDIUM\"|\"HIGH\"|\"CRITICAL\", "
            "\"blocking\": true|false, \"file\": \"...\", \"line\": 0, \"message\": \"...\"}]}.\n"
            f"Normalize every item in `raw_items`. Mark `blocking: true` when severity meets or exceeds `threshold` ({threshold.upper()}) "
            "or poses an exploitable security/secret leak risk."
        ),
        payload={"threshold": threshold.upper(), "raw_items": raw_items[:100]},
        required_keys=("findings",),
    )
    return list(verdict["findings"])


def parse_sarif_file(path: Path, threshold: str = "HIGH", *, tool_name: str = "") -> list[dict[str, Any]]:
    """Extract SARIF 2.1.0 entries and classify severity/blocking via Copilot AI."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_items: list[dict[str, Any]] = []
    for run in payload.get("runs", []):
        driver = run.get("tool", {}).get("driver", {})
        detected_tool = tool_name or driver.get("name", path.stem)
        rules = {r.get("id"): r for r in driver.get("rules", []) if r.get("id")}
        for result in run.get("results", []):
            rule_id = result.get("ruleId", "unknown")
            rule_meta = rules.get(rule_id, {})
            loc = (result.get("locations") or [{}])[0].get("physicalLocation", {})
            raw_items.append(
                {
                    "tool": detected_tool,
                    "rule_id": rule_id,
                    "level": result.get("level", "warning"),
                    "properties": result.get("properties") or rule_meta.get("properties") or {},
                    "file": loc.get("artifactLocation", {}).get("uri", ""),
                    "line": loc.get("region", {}).get("startLine", 0),
                    "message": result.get("message", {}).get("text", "")[:400],
                }
            )
    return _classify_findings_with_ai(raw_items, threshold)


def parse_sonar_file(path: Path, threshold: str = "HIGH") -> list[dict[str, Any]]:
    """Extract SonarQube JSON issues and classify severity/blocking via Copilot AI."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_items = [
        {
            "tool": "SonarQube",
            "rule_id": issue.get("rule", "unknown"),
            "sonar_severity": str(issue.get("severity", "MAJOR")),
            "file": issue.get("component", ""),
            "line": issue.get("line", 0),
            "message": str(issue.get("message", ""))[:400],
        }
        for issue in payload.get("issues", [])
    ]
    return _classify_findings_with_ai(raw_items, threshold)


def main() -> int:
    parser = argparse.ArgumentParser(description="Normalize SARIF/Sonar findings via Copilot AI.")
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

    blocking_count = sum(1 for item in all_findings if item.get("blocking"))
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
