"""Naming shared by upgrade workspace provisioning and tests."""

import hashlib
import sys


def isolation_workspace_name(workspace: str) -> str:
    """Derive a DNS label from a valid Kubernetes namespace name."""
    limit = 63
    suffix = "-isolation"
    if len(workspace) + len(suffix) <= limit:
        return workspace + suffix

    digest = hashlib.sha256(workspace.encode()).hexdigest()[:16]
    suffix = f"-{digest}{suffix}"
    return workspace[: limit - len(suffix)] + suffix


if __name__ == "__main__":
    print(isolation_workspace_name(sys.argv[1]))
