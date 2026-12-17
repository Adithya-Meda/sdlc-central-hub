"""Dual-Mode Manual Approval Gate verification backed by CODEOWNERS and actor permissions."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ALLOWED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def parse_codeowners(codeowners_path: Path) -> set[str]:
    """Extract @user handles from .github/CODEOWNERS (teams checked via association)."""
    handles: set[str] = set()
    if not codeowners_path.is_file():
        return handles
    for raw_line in codeowners_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        for token in parts[1:]:
            if token.startswith("@") and "/" not in token:
                handles.add(token.lstrip("@").lower())
    return handles


def is_authorized_approver(
    actor: str,
    author_association: str,
    codeowners_path: Path,
    require_explicit_codeowner: bool = False,
) -> tuple[bool, str]:
    """Validate that an approver is a non-bot collaborator/codeowner."""
    clean_actor = actor.strip().lower()
    if not clean_actor or clean_actor.endswith("[bot]") or clean_actor == "github-actions":
        return False, f"Bot or empty actor {actor!r} cannot approve gated actions."

    if author_association not in ALLOWED_ASSOCIATIONS:
        return False, f"Actor {actor!r} association {author_association!r} is not authorized."

    explicit_owners = parse_codeowners(codeowners_path)
    if require_explicit_codeowner and explicit_owners and clean_actor not in explicit_owners:
        return False, f"Actor {actor!r} is not listed as an individual owner in CODEOWNERS."

    return True, f"Approved by authorized maintainer {actor!r} ({author_association})."


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify manual approval gate authorization.")
    parser.add_argument("--actor", default=os.environ.get("GATE_ACTOR", ""))
    parser.add_argument(
        "--association",
        default=os.environ.get("GATE_ASSOCIATION", "OWNER"),
    )
    parser.add_argument(
        "--codeowners",
        type=Path,
        default=Path(".github/CODEOWNERS"),
    )
    parser.add_argument("--strict-codeowners", action="store_true")
    args = parser.parse_args()

    allowed, reason = is_authorized_approver(
        args.actor,
        args.association,
        args.codeowners,
        require_explicit_codeowner=args.strict_codeowners,
    )
    print(reason)
    return 0 if allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
