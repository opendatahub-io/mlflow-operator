"""Regression tests for the pull-request build-scope decision."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/pr_build_scope.py"
SPEC = importlib.util.spec_from_file_location("pr_build_scope", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class PullRequestScopeTest(unittest.TestCase):
    def test_documentation_only_changes_skip(self):
        skip, reason = MODULE.classify_paths(
            ["docs/design.md", "README.md", ".github/ISSUE_TEMPLATE/bug.md"]
        )

        self.assertTrue(skip)
        self.assertEqual(reason, "documentation-only changes")

    def test_dockerfile_change_runs(self):
        skip, reason = MODULE.classify_paths(["docs/design.md", "Dockerfile"])

        self.assertFalse(skip)
        self.assertEqual(reason, "build-relevant changes detected")

    def test_dockerfile_specific_ignore_change_runs(self):
        skip, _ = MODULE.classify_paths(["Dockerfile.dockerignore", "README.md"])

        self.assertFalse(skip)

    def test_unclassified_path_runs(self):
        skip, _ = MODULE.classify_paths(["new-build-input.txt"])

        self.assertFalse(skip)

    def test_documentation_suffix_outside_known_paths_runs(self):
        skip, _ = MODULE.classify_paths(["new-build-input.md"])

        self.assertFalse(skip)

    def test_workflow_change_runs(self):
        skip, _ = MODULE.classify_paths(
            [".github/workflows/pr-build-validation.yml"]
        )

        self.assertFalse(skip)

    def test_empty_change_set_fails_closed(self):
        skip, reason = MODULE.classify_paths([])

        self.assertFalse(skip)
        self.assertEqual(reason, "changed paths could not be determined")


if __name__ == "__main__":
    unittest.main()
