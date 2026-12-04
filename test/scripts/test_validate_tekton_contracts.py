"""Regression tests for the Konflux PipelineRun source contracts."""

from __future__ import annotations

from contextlib import redirect_stderr
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts/validate_tekton_contracts.py"
SPEC = importlib.util.spec_from_file_location("validate_tekton_contracts", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class TektonSourceContractTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name).resolve()
        workflow_dir = self.root / ".github/workflows"
        workflow_dir.mkdir(parents=True)
        shutil.copy2(
            REPO_ROOT / ".github/workflows/pr-build-validation.yml", workflow_dir
        )
        shutil.copytree(REPO_ROOT / ".tekton", self.root / ".tekton")
        shutil.copy2(REPO_ROOT / "Dockerfile", self.root / "Dockerfile")
        tests_dockerfile = self.root / "mlflow-tests/images/Dockerfile.konflux"
        tests_dockerfile.parent.mkdir(parents=True)
        shutil.copy2(
            REPO_ROOT / "mlflow-tests/images/Dockerfile.konflux", tests_dockerfile
        )
        self.original_root = MODULE.ROOT
        MODULE.ROOT = self.root

    def tearDown(self):
        MODULE.ROOT = self.original_root
        self.temp_dir.cleanup()

    def _pipeline_paths(self) -> tuple[Path, Path]:
        return (
            self.root / ".tekton/mlflow-operator-pull-request.yaml",
            self.root / ".tekton/mlflow-tests-pull-request.yaml",
        )

    def _replace_param(self, path: Path, name: str, value: str) -> None:
        document = yaml.safe_load(path.read_text())
        param = next(item for item in document["spec"]["params"] if item["name"] == name)
        param["value"] = value
        path.write_text(yaml.safe_dump(document, sort_keys=False))

    def _remove_param(self, path: Path, name: str) -> None:
        document = yaml.safe_load(path.read_text())
        document["spec"]["params"] = [
            item for item in document["spec"]["params"] if item["name"] != name
        ]
        path.write_text(yaml.safe_dump(document, sort_keys=False))

    def _assert_rejected(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MODULE.resolve_targets()

    def test_current_pipeline_runs_resolve(self):
        targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator", "tests"})

    def test_non_templated_source_url_is_rejected_in_each_pipeline_run(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                original = path.read_text()
                self._replace_param(path, "git-url", "https://example.com/fork")
                try:
                    self._assert_rejected()
                finally:
                    path.write_text(original)

    def test_commit_addressed_image_tag_is_required_in_each_pipeline_run(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                original = path.read_text()
                self._remove_param(path, "additional-tags")
                try:
                    self._assert_rejected()
                finally:
                    path.write_text(original)

    def test_non_templated_revision_is_rejected_in_each_pipeline_run(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                original = path.read_text()
                self._replace_param(path, "revision", "main")
                try:
                    self._assert_rejected()
                finally:
                    path.write_text(original)

    def test_commit_sha_annotation_must_follow_revision(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                original = path.read_text()
                document = yaml.safe_load(original)
                document["metadata"]["annotations"][
                    "build.appstudio.redhat.com/commit_sha"
                ] = "main"
                path.write_text(yaml.safe_dump(document, sort_keys=False))
                try:
                    self._assert_rejected()
                finally:
                    path.write_text(original)


class WorkflowSourceContractTest(unittest.TestCase):
    def setUp(self):
        self.workflow_path = REPO_ROOT / ".github/workflows/pr-build-validation.yml"
        self.workflow_text = self.workflow_path.read_text()
        self.workflow = yaml.safe_load(self.workflow_text)

    def test_metadata_events_and_skip_inputs_are_not_configured(self):
        triggers = self.workflow.get("on") or self.workflow.get(True)

        self.assertEqual(
            triggers["pull_request"]["types"],
            ["opened", "synchronize", "reopened"],
        )
        self.assertNotIn("PR_TITLE", self.workflow_text)
        self.assertNotIn("PR_LABELS", self.workflow_text)

    def test_every_checkout_uses_the_expected_source_revision(self):
        checkouts = 0
        for job in self.workflow["jobs"].values():
            for step in job.get("steps", []):
                if not str(step.get("uses", "")).startswith("actions/checkout@"):
                    continue
                checkouts += 1
                self.assertEqual(
                    step.get("with", {}).get("ref"), "${{ env.CHECKOUT_REF }}"
                )
        self.assertGreater(checkouts, 0)

    def test_openshift_evidence_stays_manual_and_environment_protected(self):
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/openshift-validation.yml").read_text()
        )
        triggers = workflow.get("on") or workflow.get(True)

        self.assertEqual(set(triggers), {"workflow_dispatch"})
        evidence_job = workflow["jobs"]["evidence"]
        self.assertEqual(
            evidence_job["if"],
            "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)",
        )
        self.assertEqual(evidence_job["environment"], "openshift-validation")
        self.assertEqual(evidence_job["permissions"], {"contents": "read"})
        steps = {step["name"]: step for step in evidence_job["steps"]}
        self.assertIn("Validate fixed inputs", steps)
        self.assertIn(
            "quay\\.io/opendatahub/mlflow-operator",
            steps["Validate fixed inputs"]["run"],
        )

    def test_openshift_inputs_reject_non_github_sources_and_untrusted_images(self):
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/openshift-validation.yml").read_text()
        )
        steps = {step["name"]: step for step in workflow["jobs"]["evidence"]["steps"]}
        script = steps["Validate fixed inputs"]["run"]
        digest = "sha256:" + "a" * 64
        valid = {
            "SOURCE_SHA": "b" * 40,
            "SOURCE_REPOSITORY": "https://github.com/opendatahub-io/mlflow-operator.git",
            "OPERATOR_IMAGE": f"quay.io/opendatahub/mlflow-operator@{digest}",
            "TESTS_IMAGE": f"quay.io/opendatahub/mlflow-tests@{digest}",
            "MLFLOW_IMAGE": f"quay.io/opendatahub/mlflow@{digest}",
        }

        def validate(**updates: str) -> subprocess.CompletedProcess:
            environment = os.environ.copy()
            environment.update(valid | updates)
            return subprocess.run(
                ["bash", "-c", script],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(validate().returncode, 0)
        for updates in (
            {"SOURCE_REPOSITORY": "file:///tmp/repo"},
            {"OPERATOR_IMAGE": f"quay.io/untrusted/mlflow-operator@{digest}"},
            {"TESTS_IMAGE": "quay.io/opendatahub/mlflow-tests:latest"},
            {"MLFLOW_IMAGE": f"example.com/mlflow@{digest}"},
        ):
            with self.subTest(updates=updates):
                self.assertNotEqual(validate(**updates).returncode, 0)

    def test_summary_cannot_pass_without_provenance(self):
        self.assertIn("konflux-provenance", self.workflow["jobs"]["summary"]["needs"])

    def test_manual_dispatch_does_not_require_pr_only_provenance(self):
        provenance = self.workflow["jobs"]["konflux-provenance"]
        self.assertIn("github.event_name == 'pull_request'", provenance["if"])

        summary = self.workflow["jobs"]["summary"]
        check_results = next(
            step for step in summary["steps"] if step["name"] == "Check results"
        )
        self.assertEqual(
            check_results["env"]["EVENT_NAME"], "${{ github.event_name }}"
        )
        self.assertIn('"$PROVENANCE" != "skipped"', check_results["run"])


if __name__ == "__main__":
    unittest.main()
