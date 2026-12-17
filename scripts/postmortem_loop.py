"""Generate structured lessons/*.md post-mortems and permanent regression eval cases."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return re.sub(r"-{2,}", "-", cleaned)[:48] or "incident"


def generate_postmortem_artifacts(
    repo_root: Path,
    *,
    title: str,
    metric: str,
    root_cause: str,
    rollback_target: str,
    expected_guardrail: str,
    date_str: str | None = None,
) -> dict[str, str]:
    """Write a version-controlled lessons/*.md record and an evals/cases/ regression entry."""
    day = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    slug = _slug(title)

    lessons_dir = repo_root / "lessons"
    lessons_dir.mkdir(parents=True, exist_ok=True)
    lesson_path = lessons_dir / f"{day}-{slug}.md"
    lesson_md = (
        f"# Post-Mortem Lesson: {title}\n"
        f"- **Date:** `{day}`\n"
        f"- **Breached Signal:** `{metric}`\n"
        f"- **Rollback Target Verified:** `{rollback_target}`\n\n"
        "## Root Cause\n"
        f"{root_cause}\n\n"
        "## Preventive Guardrail & Eval\n"
        f"{expected_guardrail}\n"
    )
    lesson_path.write_text(lesson_md, encoding="utf-8")

    evals_dir = repo_root / "evals" / "cases"
    evals_dir.mkdir(parents=True, exist_ok=True)
    eval_path = evals_dir / f"incident-{day}-{slug}.json"
    eval_payload = {
        "id": f"incident-{day}-{slug}",
        "kind": "regression_guardrail",
        "source_lesson": f"lessons/{lesson_path.name}",
        "description": f"Regression guard for {title}: {expected_guardrail}",
        "input": {
            "metric": metric,
            "series": [0.01, 0.01, 0.02, 0.01, 0.01, 0.18],
        },
        "expected": {
            "min_tier": "3sigma",
        },
    }
    eval_path.write_text(json.dumps(eval_payload, indent=2) + "\n", encoding="utf-8")
    return {
        "lesson_file": str(lesson_path.relative_to(repo_root).as_posix()),
        "eval_file": str(eval_path.relative_to(repo_root).as_posix()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Create post-mortem lesson and regression eval.")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--title", required=True)
    parser.add_argument("--metric", default="post_deploy_5xx_rate")
    parser.add_argument("--root-cause", required=True)
    parser.add_argument("--rollback-target", default="previous-verified-sha")
    parser.add_argument("--expected-guardrail", required=True)
    args = parser.parse_args()

    out = generate_postmortem_artifacts(
        args.repo_root.resolve(),
        title=args.title,
        metric=args.metric,
        root_cause=args.root_cause,
        rollback_target=args.rollback_target,
        expected_guardrail=args.expected_guardrail,
    )
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
