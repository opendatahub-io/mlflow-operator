#!/usr/bin/env python3
"""Decide whether a pull request can skip Konflux build validation."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


DOCUMENTATION_PREFIXES = (
    "docs/",
    ".github/ISSUE_TEMPLATE/",
    ".github/PULL_REQUEST_TEMPLATE/",
)
DOCUMENTATION_FILES = frozenset(
    {
        ".github/CODEOWNERS",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "LICENSE",
        "OWNERS",
        "OWNERS_ALIASES",
        "README.md",
        "SECURITY.md",
    }
)
def is_documentation(path: str) -> bool:
    return (
        path.startswith(DOCUMENTATION_PREFIXES)
        or path in DOCUMENTATION_FILES
    )


def classify_paths(paths: list[str]) -> tuple[bool, str]:
    normalized = [Path(path).as_posix() for path in paths if path]
    if not normalized:
        return False, "changed paths could not be determined"
    if any(not is_documentation(path) for path in normalized):
        return False, "build-relevant changes detected"
    return True, "documentation-only changes"


def changed_paths(base_ref: str) -> list[str]:
    remote_ref = f"origin/{base_ref}"
    merge_base = subprocess.run(
        ["git", "merge-base", remote_ref, "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not merge_base:
        raise RuntimeError(f"git merge-base returned no commit for {remote_ref}")
    output = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--no-renames", merge_base, "HEAD"],
        check=True,
        capture_output=True,
    ).stdout
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-ref", required=True)
    args = parser.parse_args()

    try:
        paths = changed_paths(args.base_ref)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"cannot determine pull request scope: {exc}", file=sys.stderr)
        return 1

    skip, reason = classify_paths(paths)
    print(f"skip={'true' if skip else 'false'}")
    print(f"reason={reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
