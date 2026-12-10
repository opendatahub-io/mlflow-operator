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
from unittest import mock

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts/validate_tekton_contracts.py"
SPEC = importlib.util.spec_from_file_location("validate_tekton_contracts", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

UPSTREAM_REPOSITORY = "https://github.com/opendatahub-io/mlflow-operator"
PIPELINE_PATH = "pipeline/multi-arch-container-build.yaml"


class TektonSourceContractTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name).resolve()
        workflow_dir = self.root / ".github/workflows"
        workflow_dir.mkdir(parents=True)
        shutil.copy2(
            REPO_ROOT / ".github/workflows/pr-build-validation.yml", workflow_dir
        )
        tekton_dir = self.root / ".tekton"
        tekton_dir.mkdir()
        self._write_pipeline(
            tekton_dir / "mlflow-operator-pull-request.yaml",
            "mlflow-operator",
            "Dockerfile",
        )
        self._write_pipeline(
            tekton_dir / "mlflow-tests-pull-request.yaml",
            "mlflow-tests",
            "mlflow-tests/images/Dockerfile.konflux",
        )
        (self.root / "Dockerfile").write_text("FROM scratch\n")
        tests_dockerfile = self.root / "mlflow-tests/images/Dockerfile.konflux"
        tests_dockerfile.parent.mkdir(parents=True)
        tests_dockerfile.write_text("FROM scratch\n")
        self.original_root = MODULE.ROOT
        MODULE.ROOT = self.root

    def tearDown(self):
        MODULE.ROOT = self.original_root
        self.temp_dir.cleanup()

    def _write_pipeline(
        self,
        path: Path,
        image_name: str,
        dockerfile: str,
        *,
        repository: str = UPSTREAM_REPOSITORY,
        branch: str = "main",
    ) -> None:
        document = {
            "apiVersion": "tekton.dev/v1",
            "kind": "PipelineRun",
            "metadata": {
                "annotations": {
                    "build.appstudio.openshift.io/repo": (
                        f"{repository}?rev={{{{revision}}}}"
                    ),
                    "build.appstudio.redhat.com/commit_sha": "{{revision}}",
                    "build.appstudio.redhat.com/target_branch": "{{target_branch}}",
                    "build.appstudio.redhat.com/pull_request_number": (
                        "{{pull_request_number}}"
                    ),
                    "pipelinesascode.tekton.dev/on-cel-expression": (
                        'event == "pull_request" && '
                        f'target_branch == "{branch}" && '
                        f'target_url == "{repository}"'
                    ),
                }
            },
            "spec": {
                "params": [
                    {"name": "git-url", "value": "{{source_url}}"},
                    {"name": "revision", "value": "{{revision}}"},
                    {
                        "name": "output-image",
                        "value": f"quay.io/opendatahub/{image_name}:odh-pr",
                    },
                    {"name": "dockerfile", "value": dockerfile},
                    {"name": "path-context", "value": "."},
                    {"name": "additional-tags", "value": ["odh-pr-{{revision}}"]},
                ],
                "pipelineRef": {
                    "resolver": "git",
                    "params": [
                        {
                            "name": "url",
                            "value": (
                                "https://github.com/opendatahub-io/konflux-central.git"
                            ),
                        },
                        {"name": "revision", "value": "main"},
                        {"name": "pathInRepo", "value": PIPELINE_PATH},
                    ],
                },
            },
        }
        path.write_text(yaml.safe_dump(document, sort_keys=False))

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

    def _replace_list_param(self, path: Path, name: str, value: list[str]) -> None:
        document = yaml.safe_load(path.read_text())
        param = next(item for item in document["spec"]["params"] if item["name"] == name)
        param["value"] = value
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

    def test_additional_tags_must_be_templated_on_revision_when_declared(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                original = path.read_text()
                self._replace_list_param(path, "additional-tags", ["static-tag"])
                try:
                    self._assert_rejected()
                finally:
                    path.write_text(original)

    def test_additional_tags_are_optional(self):
        for path in self._pipeline_paths():
            self._remove_param(path, "additional-tags")

        targets = MODULE.resolve_targets()

        self.assertIsNone(targets["operator"]["commitTag"])
        self.assertIsNone(targets["tests"]["commitTag"])

    def test_combined_operator_pipeline_does_not_require_a_tests_target(self):
        self._pipeline_paths()[1].unlink()

        targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator"})

    def test_branch_coverage_requires_every_pipeline_run_to_trigger(self):
        covered, _ = MODULE.branch_coverage("main")
        self.assertTrue(covered)

        covered, reason = MODULE.branch_coverage("release-1")
        self.assertFalse(covered)
        self.assertIn("mlflow-operator-pull-request.yaml", reason)

    def test_branch_coverage_supports_operator_only_checkout(self):
        self._pipeline_paths()[1].unlink()

        covered, _ = MODULE.branch_coverage("main")

        self.assertTrue(covered)

    def test_go_require_versions_accepts_single_line_and_block_forms(self):
        directives = MODULE.go_require_versions(
            "module example.com/root\n\n"
            "require example.com/api v1.2.3\n\n"
            "require (\n"
            "    example.com/other v0.9.0 // indirect\n"
            ")\n"
        )

        self.assertEqual(
            directives,
            {"example.com/api": "v1.2.3", "example.com/other": "v0.9.0"},
        )

    def test_rhds_repository_branch_and_pipeline_resolver_are_supported(self):
        repository = "https://github.com/red-hat-data-services/mlflow-operator"
        for path in self._pipeline_paths():
            document = yaml.safe_load(path.read_text())
            annotations = document["metadata"]["annotations"]
            annotations["build.appstudio.openshift.io/repo"] = (
                f"{repository}?rev={{{{revision}}}}"
            )
            annotations["pipelinesascode.tekton.dev/on-cel-expression"] = (
                'event == "pull_request" && target_branch == "rhoai-2.25" && '
                f'target_url == "{repository}"'
            )
            document["spec"]["pipelineRef"]["params"] = [
                {
                    "name": "url",
                    "value": "https://github.com/red-hat-data-services/konflux-central.git",
                },
                {"name": "revision", "value": "main"},
                {
                    "name": "pathInRepo",
                    "value": "pipeline/multi-arch-container-build.yaml",
                },
            ]
            path.write_text(yaml.safe_dump(document, sort_keys=False))

        with mock.patch.dict(
            os.environ,
            {"GITHUB_REPOSITORY": "red-hat-data-services/mlflow-operator"},
        ):
            targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator", "tests"})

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
        self.assertEqual(
            triggers["pull_request"]["branches"],
            ["main", "rhoai-*", "release-*"],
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

    def test_skip_evaluation_consults_pipeline_run_branch_coverage(self):
        steps = {
            step["name"]: step
            for step in self.workflow["jobs"]["check-skip"]["steps"]
        }

        self.assertIn("branch-coverage", steps["Evaluate skip condition"]["run"])
        self.assertIn(
            "pyyaml", steps["Install static parser dependency"]["run"].lower()
        )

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
        self.assertEqual(
            steps["Validate fixed inputs"]["run"],
            "./scripts/validate-openshift-inputs.sh",
        )
        fetch = steps["Fetch only the candidate manifest tree"]
        self.assertEqual(fetch["env"]["OVERLAY"], "${{ inputs.overlay }}")
        self.assertIn('"$RUNNER_TEMP/source/config/overlays/$OVERLAY"', fetch["run"])
        self.assertNotIn("${{ inputs.overlay }}", fetch["run"])
        self.assertEqual(workflow["env"]["TRUSTED_REGISTRY"], "${{ vars.TRUSTED_REGISTRY || 'quay.io/opendatahub' }}")
        self.assertEqual(triggers["workflow_dispatch"]["inputs"]["overlay"]["default"], "openshift")

    def test_openshift_inputs_reject_non_github_sources_and_untrusted_images(self):
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/openshift-validation.yml").read_text()
        )
        steps = {step["name"]: step for step in workflow["jobs"]["evidence"]["steps"]}
        script = REPO_ROOT / "scripts/validate-openshift-inputs.sh"
        digest = "sha256:" + "a" * 64
        valid = {
            "SOURCE_SHA": "b" * 40,
            "SOURCE_REPOSITORY": "https://github.com/opendatahub-io/mlflow-operator.git",
            "OPERATOR_IMAGE": f"quay.io/opendatahub/mlflow-operator@{digest}",
            "TESTS_IMAGE": f"quay.io/opendatahub/mlflow-tests@{digest}",
            "MLFLOW_IMAGE": f"quay.io/opendatahub/mlflow@{digest}",
            "EXPECTED_API_SERVER": "https://api.example.com:6443",
            "NAMESPACE": "mlflow-pr-bbbbbbbbbbbb-1234567890",
            "STORAGE_CLASS": "gp3-csi",
            "OVERLAY": "openshift",
            "TRUSTED_REGISTRY": "quay.io/opendatahub",
        }

        def validate(**updates: str) -> subprocess.CompletedProcess:
            environment = os.environ.copy()
            environment.update(valid | updates)
            return subprocess.run(
                [str(script)],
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
            {"STORAGE_CLASS": "Invalid Class"},
            {"NAMESPACE": "-invalid"},
            {"OVERLAY": "../openshift"},
            {"EXPECTED_API_SERVER": ""},
        ):
            with self.subTest(updates=updates):
                self.assertNotEqual(validate(**updates).returncode, 0)

        custom_registry = {
            "TRUSTED_REGISTRY": "quay.io/redhat-services-prod",
            "OPERATOR_IMAGE": f"quay.io/redhat-services-prod/build/mlflow-operator@{digest}",
            "TESTS_IMAGE": f"quay.io/redhat-services-prod/build/mlflow-tests@{digest}",
            "MLFLOW_IMAGE": f"quay.io/redhat-services-prod/build/mlflow@{digest}",
        }
        self.assertEqual(validate(**custom_registry).returncode, 0)

    def test_summary_cannot_pass_without_provenance(self):
        self.assertIn("konflux-provenance", self.workflow["jobs"]["summary"]["needs"])

    def test_openshift_script_rejects_invalid_identity_inputs(self):
        digest = "sha256:" + "a" * 64
        base = [
            str(REPO_ROOT / "scripts/validate-openshift.sh"),
            "--source-sha",
            "b" * 40,
            "--operator-image",
            f"quay.io/opendatahub/mlflow-operator@{digest}",
            "--mlflow-image",
            f"quay.io/opendatahub/mlflow@{digest}",
            "--render-only",
        ]
        cases = (
            (
                ["--storage-class", "Bad Class"],
                "--storage-class must be a DNS-1123 label",
            ),
            (["--overlay", "../rhoai"], "--overlay must be a DNS-1123 label"),
            (["--namespace", "-bad"], "--namespace must be a DNS-1123 label"),
        )
        for extra, diagnostic in cases:
            with self.subTest(extra=extra):
                completed = subprocess.run(
                    base + extra,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(completed.returncode, 0)
                self.assertIn(diagnostic, completed.stderr)

    def test_render_only_failure_skips_cluster_diagnostics(self):
        source_sha = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], text=True
        ).strip()
        digest = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            marker = temp / "oc-called"
            kustomize = temp / "kustomize"
            kustomize.write_text("#!/usr/bin/env bash\nexit 1\n")
            kustomize.chmod(0o755)
            oc = temp / "oc"
            oc.write_text(f"#!/usr/bin/env bash\necho called >> {marker!s}\nexit 1\n")
            oc.chmod(0o755)

            completed = subprocess.run(
                [
                    str(REPO_ROOT / "scripts/validate-openshift.sh"),
                    "--source-sha",
                    source_sha,
                    "--operator-image",
                    f"quay.io/opendatahub/mlflow-operator@{digest}",
                    "--mlflow-image",
                    f"quay.io/opendatahub/mlflow@{digest}",
                    "--render-only",
                    "--kustomize",
                    str(kustomize),
                    "--oc",
                    str(oc),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            oc_called = marker.exists()

        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(oc_called, "render-only failures must not contact a cluster")
        self.assertNotIn("OpenShift diagnostics", completed.stderr)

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
        self.assertEqual(check_results["run"], "./scripts/summarize-pr-build.sh")


if __name__ == "__main__":
    unittest.main()
