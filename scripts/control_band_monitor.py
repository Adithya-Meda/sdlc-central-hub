"""Deterministic statistical control-band detector for Closed-Loop Maintain (Stage 6)."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml


def compute_baseline_stats(series: list[float]) -> tuple[float, float]:
    """Return (mean, stddev) for a numeric baseline series."""
    if not series:
        return 0.0, 0.0
    mean = sum(series) / len(series)
    if len(series) < 2:
        return mean, 0.0
    variance = sum((x - mean) ** 2 for x in series) / len(series)
    return mean, math.sqrt(variance)


def evaluate_western_electric(
    series: list[float],
    *,
    higher_is_worse: bool = True,
    min_floor_stddev: float = 0.01,
) -> dict[str, Any]:
    """Evaluate the latest observation against 1sigma/2sigma/3sigma Western Electric bands."""
    if len(series) < 4:
        latest = series[-1] if series else 0.0
        return {
            "status": "insufficient_history",
            "tier": "normal",
            "latest": latest,
            "mean": latest,
            "stddev": 0.0,
            "z_score": 0.0,
            "rule": "fewer than 4 baseline observations",
        }

    baseline = series[:-1]
    latest = series[-1]
    mean, stddev = compute_baseline_stats(baseline)
    effective_sd = max(stddev, min_floor_stddev)
    z = (latest - mean) / effective_sd if higher_is_worse else (mean - latest) / effective_sd

    recent_z = [
        ((val - mean) / effective_sd if higher_is_worse else (mean - val) / effective_sd)
        for val in series[-5:]
    ]

    if z >= 3.0:
        tier, rule = "3sigma", "single point >= 3sigma above baseline"
    elif z >= 2.0 or (len(recent_z) >= 3 and sum(1 for v in recent_z[-3:] if v >= 2.0) >= 2):
        tier, rule = "2sigma", "breach >= 2sigma (or 2 of 3 >= 2sigma)"
    elif z >= 1.0 or (len(recent_z) >= 5 and sum(1 for v in recent_z[-5:] if v >= 1.0) >= 4):
        tier, rule = "1sigma", "drift >= 1sigma (or 4 of 5 >= 1sigma)"
    else:
        tier, rule = "normal", "within normal control band"

    return {
        "status": "breach" if tier != "normal" else "healthy",
        "tier": tier,
        "latest": round(latest, 4),
        "mean": round(mean, 4),
        "stddev": round(stddev, 4),
        "z_score": round(z, 3),
        "rule": rule,
    }


def fetch_github_ci_failure_series(repo: str, token: str, buckets: int = 10) -> list[float]:
    """Build deterministic CI failure-rate buckets from recent GitHub Actions runs."""
    if not repo or not token:
        return []
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    url = f"{api_url}/repos/{repo}/actions/runs?per_page=100"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "sdlc-control-band-monitor",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, json.JSONDecodeError, OSError):
        return []

    runs = [
        r
        for r in reversed(data.get("workflow_runs", []))
        if r.get("status") == "completed" and r.get("conclusion") in {"success", "failure"}
    ]
    if len(runs) < 8:
        return []

    chunk = max(2, len(runs) // buckets)
    rates: list[float] = []
    for i in range(0, len(runs), chunk):
        grp = runs[i : i + chunk]
        if len(grp) < 2:
            continue
        failures = sum(1 for r in grp if r.get("conclusion") == "failure")
        rates.append(round(failures / len(grp), 4))
    return rates[-buckets:]


def evaluate_bands_config(
    bands_cfg: dict[str, Any],
    observed_series: dict[str, list[float]],
) -> dict[str, Any]:
    """Evaluate all configured metrics against bands.yaml tier definitions."""
    metrics_cfg = bands_cfg.get("metrics", {})
    results: dict[str, Any] = {}
    highest_tier = "normal"
    tier_rank = {"normal": 0, "1sigma": 1, "2sigma": 2, "3sigma": 3}

    for name, spec in metrics_cfg.items():
        series = observed_series.get(name, [])
        higher_worse = spec.get("direction", "higher_is_worse") == "higher_is_worse"
        min_sd = float(spec.get("min_floor_stddev", 0.01))
        eval_res = evaluate_western_electric(
            series,
            higher_is_worse=higher_worse,
            min_floor_stddev=min_sd,
        )
        tier_cfg = (spec.get("tiers") or {}).get(eval_res["tier"], {})
        eval_res["configured_action"] = tier_cfg.get("action", "none")
        eval_res["routes"] = tier_cfg.get("routes", [])
        results[name] = eval_res
        if tier_rank.get(eval_res["tier"], 0) > tier_rank[highest_tier]:
            highest_tier = eval_res["tier"]

    return {
        "highest_tier": highest_tier,
        "metrics": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run deterministic Stage 6 control-band check.")
    parser.add_argument("--bands-config", type=Path, required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--metrics-json", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    bands_cfg = yaml.safe_load(args.bands_config.read_text(encoding="utf-8")) or {}
    observed: dict[str, list[float]] = {}
    if args.metrics_json and args.metrics_json.is_file():
        observed = json.loads(args.metrics_json.read_text(encoding="utf-8"))
    else:
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        ci_series = fetch_github_ci_failure_series(args.repo, token)
        if ci_series:
            observed["ci_failure_rate"] = ci_series

    report = evaluate_bands_config(bands_cfg, observed)
    rendered = json.dumps(report, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
