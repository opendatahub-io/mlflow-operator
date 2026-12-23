"""Regression tests for the Konflux PipelineRun source contracts."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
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
        repository = mock.patch.dict(
            os.environ,
            {
                "GITHUB_REPOSITORY": "opendatahub-io/mlflow-operator",
                # The workflow exports TRUSTED_REGISTRY; tests that care set it.
                "TRUSTED_REGISTRY": "",
            },
        )
        repository.start()
        self.addCleanup(repository.stop)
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

    def _replace_cel_expression(self, path: Path, expression: str) -> None:
        document = yaml.safe_load(path.read_text())
        document["metadata"]["annotations"][
            "pipelinesascode.tekton.dev/on-cel-expression"
        ] = expression
        path.write_text(yaml.safe_dump(document, sort_keys=False))

    def _assert_rejected(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MODULE.resolve_targets()

    def test_current_pipeline_runs_resolve(self):
        targets = MODULE.resolve_targets(base_ref="main")

        self.assertEqual(set(targets), {"operator", "tests"})

    def test_target_environment_prefers_amd64_when_arm64_is_listed_first(self):
        path = self._pipeline_paths()[0]
        document = yaml.safe_load(path.read_text())
        document["spec"]["params"].append(
            {"name": "build-platforms", "value": ["linux-m2xlarge/arm64", "linux/x86_64"]}
        )
        path.write_text(yaml.safe_dump(document, sort_keys=False))
        with redirect_stdout(io.StringIO()) as output:
            MODULE.emit_target_env("operator")

        self.assertIn("SIM_TARGET_DOCKER_PLATFORM=linux/amd64", output.getvalue())
        self.assertEqual(MODULE.docker_platform(["linux-m2xlarge/arm64"]), "linux/arm64")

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

    def test_branch_coverage_requires_at_least_one_matching_pipeline_run(self):
        covered, _ = MODULE.branch_coverage("main")
        self.assertTrue(covered)

        covered, reason = MODULE.branch_coverage("release-1")
        self.assertFalse(covered)
        self.assertIn("mlflow-operator-pull-request.yaml", reason)

    def test_branch_coverage_tolerates_extra_branch_targeted_pipeline_runs(self):
        operator, _ = self._pipeline_paths()
        document = yaml.safe_load(operator.read_text())
        annotations = document["metadata"]["annotations"]
        annotations["pipelinesascode.tekton.dev/on-cel-expression"] = (
            'event == "pull_request" && target_branch == "release-1" && '
            f'target_url == "{UPSTREAM_REPOSITORY}"'
        )
        operator.write_text(yaml.safe_dump(document, sort_keys=False))

        covered, reason = MODULE.branch_coverage("main")

        self.assertTrue(covered)
        self.assertIn("mlflow-tests-pull-request.yaml", reason)

        # A positive skip-policy decision is not enough to run the ODH gate:
        # both of its required image builds must cover the PR base branch.
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            MODULE.resolve_targets(base_ref="main")
        self.assertIn(operator.name, error.getvalue())
        self.assertIn("no Konflux PR build for base branch 'main'", error.getvalue())

    def test_branch_coverage_supports_operator_only_checkout(self):
        self._pipeline_paths()[1].unlink()

        covered, _ = MODULE.branch_coverage("main")

        self.assertTrue(covered)

    def test_branch_coverage_treats_a_cel_branch_as_a_literal(self):
        for path in self._pipeline_paths():
            self._replace_cel_expression(
                path,
                'event == "pull_request" && '
                'target_branch == "release-*" && '
                f'target_url == "{UPSTREAM_REPOSITORY}"',
            )

        covered, _ = MODULE.branch_coverage("release-1")
        self.assertFalse(covered)

        covered, _ = MODULE.branch_coverage("release-*")
        self.assertTrue(covered)

    def test_branch_coverage_can_read_an_external_checkout(self):
        covered, _ = MODULE.branch_coverage("main", self.root)

        self.assertTrue(covered)

    def test_cel_trigger_tolerates_extra_konflux_clauses(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                self._replace_cel_expression(
                    path,
                    'event == "pull_request" && '
                    'target_branch == "main" && '
                    'target_url == "'
                    f'{UPSTREAM_REPOSITORY}" && '
                    'konflux_cluster == "stone-prod-p01" && '
                    '!(issue_comment.c.body in ["/retest", "/cancel"]) && '
                    'files.all.exists(x, !x.matches("docs/.*"))',
                )

        targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator", "tests"})

    def test_cel_trigger_accepts_a_multi_event_disjunction(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                self._replace_cel_expression(
                    path,
                    '(event == "pull_request" || event == "issue_comment")',
                )

        targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator", "tests"})

    def test_cel_trigger_rejects_a_mixed_field_disjunction(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                self._replace_cel_expression(
                    path,
                    'event == "pull_request" || target_branch == "main" && '
                    f'target_url == "{UPSTREAM_REPOSITORY}"',
                )
                self._assert_rejected()

    def test_cel_trigger_rejects_a_non_pull_request_event(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                self._replace_cel_expression(path, 'event == "push"')
                self._assert_rejected()

    def test_cel_trigger_rejects_a_foreign_target_url(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                self._replace_cel_expression(
                    path,
                    'event == "pull_request" && '
                    'target_branch == "main" && '
                    'target_url == "https://github.com/other/repo"',
                )
                self._assert_rejected()

    def test_branch_coverage_treats_an_unconstrained_branch_as_any_branch(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                self._replace_cel_expression(
                    path,
                    '(event == "pull_request" || event == "issue_comment")',
                )

        covered, reason = MODULE.branch_coverage("release-1")

        self.assertTrue(covered)
        self.assertIn("release-1", reason)

    def test_branch_coverage_reports_an_unreadable_trigger_instead_of_exiting(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                self._replace_cel_expression(
                    path,
                    'event == "pull_request" && target_branch == "main" && '
                    'event == "issue_comment" || tag == "v1"',
                )

        covered, reason = MODULE.branch_coverage("main")

        self.assertFalse(covered)
        self.assertIn("unreadable pull_request CEL trigger", reason)

    def test_cel_trigger_accepts_the_supported_conjunction_in_any_order(self):
        for path in self._pipeline_paths():
            self._replace_cel_expression(
                path,
                f'target_url == "{UPSTREAM_REPOSITORY}" && '
                'event == "pull_request" && '
                'target_branch == "main"',
            )

        targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator", "tests"})

    def test_cel_trigger_preserves_nested_conjuncts(self):
        for path in self._pipeline_paths():
            self._replace_cel_expression(
                path,
                '((event == "pull_request" || event == "issue_comment") && '
                f'(target_branch == "main" && target_url == "{UPSTREAM_REPOSITORY}"))',
            )

        self.assertTrue(MODULE.branch_coverage("main")[0])
        self.assertFalse(MODULE.branch_coverage("release-1")[0])
        self.assertEqual(set(MODULE.resolve_targets(base_ref="main")), {"operator", "tests"})

    def test_single_quoted_cel_branch_still_limits_the_target(self):
        operator, _ = self._pipeline_paths()
        self._replace_cel_expression(
            operator,
            "(event == 'pull_request' && target_branch == 'release-1')",
        )

        self.assertFalse(MODULE.branch_coverage("release-2")[0])
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            MODULE.resolve_targets(base_ref="main")
        self.assertIn("no Konflux PR build for base branch 'main'", error.getvalue())

    def test_cel_disjunction_accepts_mixed_quote_delimiters(self):
        for path in self._pipeline_paths():
            self._replace_cel_expression(
                path,
                "(event == 'pull_request' || event == \"issue_comment\") && "
                f"(target_branch == 'main' && target_url == '{UPSTREAM_REPOSITORY}')",
            )

        self.assertEqual(set(MODULE.resolve_targets(base_ref="main")), {"operator", "tests"})

    def test_cel_rejects_unsupported_comparisons_of_modeled_fields(self):
        operator, _ = self._pipeline_paths()
        for constraint in ("!(target_branch == 'main')", "'release-1' == target_branch"):
            with self.subTest(constraint=constraint):
                self._replace_cel_expression(
                    operator, f"event == 'pull_request' && {constraint}"
                )
                with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
                    MODULE.resolve_targets(base_ref="main")
                self.assertIn("unsupported pull_request CEL comparison", error.getvalue())

    def test_cel_ignores_field_names_in_unrelated_string_literals(self):
        operator, _ = self._pipeline_paths()
        self._replace_cel_expression(
            operator,
            'event == "pull_request" && target_branch == "main" && '
            r'files.all.exists(x, x.matches("docs/\"target_branch\"/.*"))',
        )

        self.assertEqual(set(MODULE.resolve_targets(base_ref="main")), {"operator", "tests"})

    def test_output_image_outside_the_trusted_registry_is_rejected(self):
        for path in self._pipeline_paths():
            with self.subTest(path=path.name):
                original = path.read_text()
                self._replace_param(
                    path, "output-image", "ghcr.io/example/mlflow-operator:odh-pr"
                )
                try:
                    with mock.patch.dict(
                        os.environ, {"TRUSTED_REGISTRY": "quay.io/opendatahub"}
                    ), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        MODULE.resolve_targets()
                finally:
                    path.write_text(original)

    def test_output_image_inside_the_trusted_registry_is_accepted(self):
        with mock.patch.dict(
            os.environ, {"TRUSTED_REGISTRY": "quay.io/opendatahub"}
        ):
            targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator", "tests"})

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

    def test_go_replace_targets_accepts_single_line_and_block_forms(self):
        targets = MODULE.go_replace_targets(
            "module example.com/root\n\n"
            "replace example.com/api => ./api\n\n"
            "replace (\n"
            "    example.com/other => ../other\n"
            ")\n"
        )

        self.assertEqual(
            targets,
            {"example.com/api": "./api", "example.com/other": "../other"},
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

    def test_rhds_plural_pipeline_path_is_supported(self):
        for path in self._pipeline_paths():
            document = yaml.safe_load(path.read_text())
            for item in document["spec"]["pipelineRef"]["params"]:
                if item["name"] == "pathInRepo":
                    item["value"] = "pipelines/multi-arch-container-build.yaml"
            path.write_text(yaml.safe_dump(document, sort_keys=False))

        targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator", "tests"})

    def test_combined_rhds_pipeline_maps_to_the_operator_role(self):
        operator, tests = self._pipeline_paths()
        tests.unlink()
        self._replace_param(
            operator,
            "output-image",
            "quay.io/rhoai/odh-mlflow-operator-rhel9:odh-pr",
        )

        targets = MODULE.resolve_targets()

        self.assertEqual(set(targets), {"operator"})
        self.assertEqual(
            targets["operator"]["image"],
            "quay.io/rhoai/odh-mlflow-operator-rhel9:odh-pr",
        )

    def test_rhds_tests_role_is_derived_from_the_pipeline_name(self):
        _, tests = self._pipeline_paths()
        self._replace_param(
            tests,
            "output-image",
            "quay.io/rhoai/pull-request-pipelines:mlflow-tests-{{revision}}",
        )

        targets = MODULE.resolve_targets()

        self.assertIn("tests", targets)
        self.assertEqual(
            targets["tests"]["image"],
            "quay.io/rhoai/pull-request-pipelines:mlflow-tests-{{revision}}",
        )

    def test_runtime_targets_expand_output_image_tag_at_the_source_sha(self):
        _, tests = self._pipeline_paths()
        template = "quay.io/opendatahub/mlflow-tests:pr-{{revision}}"
        self._replace_param(tests, "output-image", template)
        sha = "a" * 40
        expected = f"quay.io/opendatahub/mlflow-tests:pr-{sha}"

        with (
            mock.patch.object(sys, "argv", [str(SCRIPT), "targets", "--source-sha", sha]),
            redirect_stdout(io.StringIO()) as output,
        ):
            MODULE.main()
        target = yaml.safe_load(output.getvalue())["tests"]
        self.assertEqual(target["image"], expected)
        self.assertEqual(target["imageRepository"], "quay.io/opendatahub/mlflow-tests")

        with (
            mock.patch.object(MODULE.subprocess, "check_output", return_value=sha + "\n") as git,
            redirect_stdout(io.StringIO()) as output,
        ):
            MODULE.emit_target_env("tests")
        git.assert_called_once_with(["git", "rev-parse", "--verify", "HEAD"], cwd=self.root, text=True)
        self.assertIn(f"SIM_TARGET_IMAGE={expected}\n", output.getvalue())
        self.assertEqual(MODULE.resolve_targets()["tests"]["image"], template)

    def test_revision_template_cannot_change_the_output_image_repository(self):
        _, tests = self._pipeline_paths()
        self._replace_param(tests, "output-image", "quay.io/opendatahub/mlflow-tests-{{revision}}:pr")
        self._assert_rejected()

    def test_dockerfile_may_be_ignored_unless_copied_into_the_image(self):
        (self.root / ".dockerignore").write_text("Dockerfile\n")
        targets = MODULE.resolve_targets()
        with redirect_stdout(io.StringIO()):
            MODULE.assert_dockerignore_contract(targets)

        (self.root / "Dockerfile").write_text('FROM scratch\nCOPY ["Dockerfile", "/recipe"]\n')
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            MODULE.assert_dockerignore_contract(targets)
        self.assertIn("Dockerfile (excluded by 'Dockerfile')", error.getvalue())

    def test_hermetic_pipeline_runs_are_accepted(self):
        for path in self._pipeline_paths():
            document = yaml.safe_load(path.read_text())
            document["spec"]["params"].append(
                {"name": "hermetic", "value": "true"}
            )
            path.write_text(yaml.safe_dump(document, sort_keys=False))

        targets = MODULE.resolve_targets()
        MODULE.assert_tekton_contracts()

        self.assertEqual(targets["operator"]["hermetic"], "true")

    def test_invalid_hermetic_value_is_rejected(self):
        path = self._pipeline_paths()[0]
        document = yaml.safe_load(path.read_text())
        document["spec"]["params"].append({"name": "hermetic", "value": "yes"})
        path.write_text(yaml.safe_dump(document, sort_keys=False))

        self._assert_rejected()

    def test_multi_arch_platforms_are_accepted_when_amd64_is_present(self):
        platforms = ["linux/x86_64", "linux-m2xlarge/arm64"]
        for path in self._pipeline_paths():
            document = yaml.safe_load(path.read_text())
            document["spec"]["params"].append(
                {"name": "build-platforms", "value": list(platforms)}
            )
            path.write_text(yaml.safe_dump(document, sort_keys=False))

        MODULE.assert_tekton_contracts()

        targets = MODULE.resolve_targets()
        self.assertEqual(targets["operator"]["platforms"], platforms)

    def test_platforms_without_amd64_are_rejected(self):
        for path in self._pipeline_paths():
            document = yaml.safe_load(path.read_text())
            document["spec"]["params"].append(
                {"name": "build-platforms", "value": ["linux-m2xlarge/arm64"]}
            )
            path.write_text(yaml.safe_dump(document, sort_keys=False))

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MODULE.assert_tekton_contracts()

    def test_mlflow_image_variable_accepts_any_digest_pinned_fallback(self):
        for image in ("quay.io/opendatahub/mlflow", "quay.io/rhoai/mlflow"):
            self.assertTrue(
                MODULE.valid_mlflow_image_var(
                    "${{ vars.MLFLOW_IMAGE || '" + image + "@sha256:" + "a" * 64 + "' }}"
                )
            )
        for value in (
            "${{ vars.MLFLOW_IMAGE || 'quay.io/opendatahub/mlflow:latest' }}",
            "${{ vars.MLFLOW_IMAGE }}",
            "quay.io/opendatahub/mlflow@sha256:" + "a" * 64,
        ):
            self.assertFalse(MODULE.valid_mlflow_image_var(value))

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

    def test_pr_validation_entrypoints_only_run_in_odh(self):
        guard = "github.repository == 'opendatahub-io/mlflow-operator'"
        jobs = self.workflow["jobs"]
        self.assertEqual(jobs["check-skip"]["if"], guard)
        self.assertEqual(jobs["summary"]["if"], "always() && " + guard)

    def test_target_resolution_requires_both_odh_roles_before_provenance(self):
        job = self.workflow["jobs"]["resolve-targets"]
        step = next(step for step in job["steps"] if step.get("id") == "targets")
        self.assertEqual(step["env"]["BASE_REF"], "${{ github.base_ref }}")
        self.assertIn('args+=(--base-ref "$BASE_REF")', step["run"])
        self.assertIn('args=(--source-sha "$CHECKOUT_REF")', step["run"])
        self.assertIn('has("operator") and has("tests")', step["run"])
        self.assertIn("resolve-targets", self.workflow["jobs"]["konflux-provenance"]["needs"])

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
        self.assertEqual(
            self.workflow["env"]["CHECKOUT_REF"],
            "${{ github.event.pull_request.head.sha || github.sha }}",
        )
        candidate_checkouts = 0
        trusted_checkouts = 0
        for job in self.workflow["jobs"].values():
            for step in job.get("steps", []):
                if not str(step.get("uses", "")).startswith("actions/checkout@"):
                    continue
                if step.get("with", {}).get("path") == "trusted-base":
                    trusted_checkouts += 1
                    self.assertEqual(
                        step.get("with", {}).get("ref"), "${{ github.base_ref }}"
                    )
                else:
                    candidate_checkouts += 1
                    self.assertEqual(
                        step.get("with", {}).get("ref"), "${{ env.CHECKOUT_REF }}"
                    )
        self.assertGreater(candidate_checkouts, 0)
        self.assertEqual(trusted_checkouts, 1)

    def test_skip_evaluation_consults_pipeline_run_branch_coverage(self):
        steps = {
            step["name"]: step
            for step in self.workflow["jobs"]["check-skip"]["steps"]
        }

        self.assertIn("branch-coverage", steps["Evaluate skip condition"]["run"])
        self.assertIn(
            "pyyaml", steps["Install static parser dependency"]["run"].lower()
        )

    def test_skip_eligibility_uses_trusted_base_coverage(self):
        steps = {
            step["name"]: step
            for step in self.workflow["jobs"]["check-skip"]["steps"]
        }
        run = steps["Evaluate skip condition"]["run"]

        self.assertIn("Checkout trusted base policy", steps)
        trusted = 'python3 "$trusted_script" branch-coverage'
        candidate = "python3 scripts/validate_tekton_contracts.py branch-coverage"
        self.assertIn(
            "trusted_script=trusted-base/scripts/validate_tekton_contracts.py", run
        )
        self.assertIn(trusted, run)
        self.assertIn(candidate, run)
        self.assertLess(run.index(trusted), run.index(candidate))
        self.assertNotIn("--root trusted-base", run)
        self.assertIn("The candidate removes Konflux PR build coverage", run)

    def test_docs_only_skip_uses_the_trusted_scope_classifier(self):
        steps = {
            step["name"]: step
            for step in self.workflow["jobs"]["check-skip"]["steps"]
        }
        run = steps["Evaluate skip condition"]["run"]

        self.assertIn(
            "trusted_scope=trusted-base/scripts/pr_build_scope.py", run
        )
        trusted = 'python3 "$trusted_scope" --base-ref'
        candidate = "python3 scripts/pr_build_scope.py --base-ref"
        self.assertIn(trusted, run)
        self.assertNotIn(candidate, run)

    def test_missing_trusted_skip_policy_runs_full_validation(self):
        steps = {step["name"]: step for step in self.workflow["jobs"]["check-skip"]["steps"]}
        step = steps["Evaluate skip condition"]
        head = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate_scripts = root / "scripts"
            candidate_scripts.mkdir()
            for name in ("pr_build_scope.py", "validate_tekton_contracts.py"):
                (candidate_scripts / name).write_text('raise AssertionError("candidate helper ran")\n')
            git = root / "git"
            git.write_text(f"#!/bin/bash\nprintf '%s\\n' {head}\n")
            git.chmod(0o755)
            output = root / "output"
            completed = subprocess.run(
                ["bash", "-e", "-c", step["run"]],
                cwd=root,
                env=os.environ | {
                    "PATH": f"{root}:{os.environ['PATH']}",
                    "EVENT_NAME": "pull_request",
                    "EXPECTED_REF": head,
                    "BASE_REF": "main",
                    "GITHUB_OUTPUT": str(output),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(output.read_text().splitlines()[0], "skip=false")

    def test_summary_surfaces_signature_verification(self):
        provenance = self.workflow["jobs"]["konflux-provenance"]
        self.assertIn(
            "operator-signature-verified",
            provenance["outputs"],
        )
        self.assertIn("tests-signature-verified", provenance["outputs"])

        summary = self.workflow["jobs"]["summary"]
        run_env = summary["steps"][-1]["env"]
        self.assertIn("PROVENANCE_OPERATOR_SIGNATURE", run_env)
        self.assertIn("PROVENANCE_TESTS_SIGNATURE", run_env)

        script = summary["steps"][-1]["run"]
        self.assertIn("describe_signature()", script)
        self.assertIn("unverified registry payload", script)
        self.assertIn("| Provenance Signatures |", script)

    def test_signature_outputs_distinguish_unverified_from_missing(self):
        job = self.workflow["jobs"]["konflux-provenance"]
        run = next(step["run"] for step in job["steps"] if step.get("id") == "verify")
        for role in ("operator", "tests"):
            line = next(line for line in run.splitlines() if f"{role}-signature-verified=" in line)
            match = re.search(r"jq -r '([^']+)'", line)
            self.assertIsNotNone(match)
            for payload, expected in [
                ('{"signatureCryptographicallyVerified":false}', "false"),
                ('{"signatureCryptographicallyVerified":true}', "true"),
                ("{}", ""),
            ]:
                with self.subTest(role=role, expected=expected):
                    result = subprocess.run(
                        ["jq", "-r", match.group(1)],
                        input=f'{{"roles":{{"{role}":{payload}}}}}',
                        text=True,
                        capture_output=True,
                        check=True,
                    )
                    self.assertEqual(result.stdout.strip(), expected)

    def test_provenance_lookup_stays_inside_the_trusted_registry(self):
        self.assertEqual(
            self.workflow["env"]["TRUSTED_REGISTRY"],
            "${{ vars.TRUSTED_REGISTRY || 'quay.io/opendatahub' }}",
        )

    def test_openshift_evidence_stays_manual_and_environment_protected(self):
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/openshift-validation.yml").read_text()
        )
        triggers = workflow.get("on") or workflow.get(True)

        self.assertEqual(set(triggers), {"workflow_dispatch"})
        evidence_job = workflow["jobs"]["evidence"]
        self.assertEqual(
            evidence_job["if"], "github.repository == 'opendatahub-io/mlflow-operator'"
        )
        self.assertEqual(evidence_job["environment"], "openshift-validation")
        self.assertEqual(evidence_job["permissions"], {"contents": "read"})
        steps = {step["name"]: step for step in evidence_job["steps"]}
        guard = steps["Enforce default-branch dispatch"]
        self.assertEqual(
            guard["if"],
            "github.ref != format('refs/heads/{0}', github.event.repository.default_branch)",
        )
        self.assertIn("exit 1", guard["run"])
        self.assertIn("Validate fixed inputs", steps)
        self.assertEqual(
            steps["Validate fixed inputs"]["run"],
            "./scripts/validate-openshift-inputs.sh",
        )
        fetch = steps["Fetch only the candidate manifest tree"]
        self.assertEqual(fetch["env"]["OVERLAY"], "${{ inputs.overlay }}")
        self.assertIn('"$RUNNER_TEMP/source/config/overlays/$OVERLAY"', fetch["run"])
        self.assertNotIn("${{ inputs.overlay }}", fetch["run"])
        validate = steps["Validate OpenShift service CA and MLflow handoff"]
        self.assertIn('--tests-image "$TESTS_IMAGE"', validate["run"])
        self.assertEqual(workflow["env"]["TRUSTED_REGISTRY"], "${{ vars.TRUSTED_REGISTRY || 'quay.io/opendatahub' }}")
        self.assertEqual(triggers["workflow_dispatch"]["inputs"]["overlay"]["default"], "openshift")
        self.assertTrue(
            triggers["workflow_dispatch"]["inputs"]["tests_image"]["required"]
        )

    def test_openshift_server_probe_uses_the_supplied_kubeconfig(self):
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/openshift-validation.yml").read_text()
        )
        steps = {step["name"]: step for step in workflow["jobs"]["evidence"]["steps"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "github-env"
            kubeconfig = root / "kubeconfig"
            oc = root / "oc"
            oc.write_text(
                '#!/bin/bash\nset -euo pipefail\n'
                '[[ "$#" == 3 && "$1" == "--kubeconfig=$RUNNER_TEMP/kubeconfig" && '
                '"$2" == whoami && "$3" == --show-server ]]\n'
                '[[ "$(cat "$RUNNER_TEMP/kubeconfig")" == "test kubeconfig" ]]\n'
            )
            oc.chmod(0o755)

            completed = subprocess.run(
                ["bash", "-e", "-c", steps["Install disposable-cluster kubeconfig"]["run"]],
                env=os.environ | {
                    "PATH": f"{root}:{os.environ['PATH']}",
                    "RUNNER_TEMP": tmp,
                    "GITHUB_ENV": str(env_file),
                    "OPENSHIFT_KUBECONFIG": "test kubeconfig",
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(env_file.read_text(), f"KUBECONFIG={kubeconfig}\n")
            self.assertEqual(kubeconfig.stat().st_mode & 0o777, 0o600)

    def test_openshift_inputs_reject_non_github_sources_and_untrusted_images(self):
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/openshift-validation.yml").read_text()
        )
        steps = {step["name"]: step for step in workflow["jobs"]["evidence"]["steps"]}
        script = REPO_ROOT / "scripts/validate-openshift-inputs.sh"
        digest = "sha256:" + "a" * 64
        valid = {
            "GITHUB_REPOSITORY": "opendatahub-io/mlflow-operator",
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
        missing_tests = validate(TESTS_IMAGE="")
        self.assertNotEqual(missing_tests.returncode, 0)
        self.assertIn("TESTS_IMAGE", missing_tests.stderr)
        self.assertEqual(
            validate(GITHUB_REPOSITORY="example/operator-only", TESTS_IMAGE="").returncode, 0
        )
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

    def test_summary_does_not_checkout_or_run_repository_scripts(self):
        summary = self.workflow["jobs"]["summary"]
        self.assertEqual([step["name"] for step in summary["steps"]], ["Check results"])
        self.assertIn("konflux-provenance", summary["needs"])
        self.assertNotIn("scripts/", summary["steps"][0]["run"])

    def test_inline_summary_checks_all_platform_reported_results(self):
        run = self.workflow["jobs"]["summary"]["steps"][0]["run"]
        phases = ("RESOLVE", "STATIC", "HERMETIC", "OPERATOR_IMAGE", "TESTS_IMAGE", "OPERATOR_KIND", "PROVENANCE")
        passed = dict.fromkeys(phases, "success") | {
            "CHECK_SKIP": "success",
            "SKIP": "false",
            "REASON": "build-relevant changes detected",
            "EVENT_NAME": "pull_request",
            "PROVENANCE_OPERATOR_SIGNATURE": "false",
            "PROVENANCE_TESTS_SIGNATURE": "true",
        }
        skipped = dict.fromkeys(phases, "skipped") | {
            "SKIP": "true",
            "REASON": "documentation-only changes",
        }
        cases = [
            ({}, 0, "unverified registry payload; tests: cosign-verified"),
            (skipped, 0, "documentation-only changes"),
            (skipped | {"TESTS_IMAGE": "failure"}, 1, "Skipped validation job"),
            ({"CHECK_SKIP": "failure"}, 1, "Skip evaluation"),
            ({"SKIP": ""}, 1, "Skip decision"),
            ({"EVENT_NAME": "workflow_dispatch", "PROVENANCE": "skipped"}, 0, "All validations passed"),
            ({"EVENT_NAME": "workflow_dispatch"}, 1, "Konflux provenance"),
        ]
        for phase in phases:
            for conclusion in ("skipped", "failure"):
                cases.append(({phase: conclusion}, 1, "expected 'success'"))
        with tempfile.TemporaryDirectory() as tmp:
            for overrides, status, message in cases:
                with self.subTest(overrides=overrides):
                    result = subprocess.run(
                        ["bash", "-e", "-c", run],
                        cwd=tmp,
                        env=os.environ | passed | overrides,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                    self.assertIn(message, result.stdout + result.stderr)

    def test_provenance_cosign_verification_stays_optional(self):
        steps = {
            step["name"]: step
            for step in self.workflow["jobs"]["konflux-provenance"]["steps"]
        }

        self.assertNotIn("Require a configured cosign verification key", steps)
        for name, step in steps.items():
            guard = str(step.get("if", ""))
            self.assertNotIn("KONFLUX_COSIGN_PUBLIC_KEY == ''", guard, name)
        install = steps["Install cosign when signature verification is configured"]
        self.assertIn("KONFLUX_COSIGN_PUBLIC_KEY", install["if"])

    def test_kind_overlay_pulls_manager_image_when_not_preloaded(self):
        patch = yaml.safe_load(
            (
                REPO_ROOT
                / ".github/test-infra/overlays/kind/manager-patch.yaml"
            ).read_text()
        )
        container = patch["spec"]["template"]["spec"]["containers"][0]

        self.assertEqual(container["name"], "manager")
        self.assertEqual(container["imagePullPolicy"], "IfNotPresent")

    def test_openshift_help_advertises_the_source_tree_sha(self):
        completed = subprocess.run(
            [str(REPO_ROOT / "scripts/validate-openshift.sh"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0)
        self.assertIn("--source-tree-sha", completed.stdout)
        self.assertNotIn("--manifest-tree-sha", completed.stdout)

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

    def _clean_manifest_tree(self, temp: Path) -> tuple[Path, str, str]:
        source_sha = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], text=True
        ).strip()
        source_tree_sha = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", f"{source_sha}:config"],
            text=True,
        ).strip()
        source = temp / "source"
        source.mkdir()
        archive = temp / "config.tar"
        with archive.open("wb") as handle:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(REPO_ROOT),
                    "archive",
                    "--format=tar",
                    source_sha,
                    "config",
                ],
                stdout=handle,
                check=True,
            )
        subprocess.run(
            ["tar", "-xf", str(archive), "-C", str(source)],
            check=True,
        )
        return source, source_sha, source_tree_sha

    def test_render_only_failure_skips_cluster_diagnostics(self):
        digest = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            source, source_sha, source_tree_sha = self._clean_manifest_tree(temp)
            marker = temp / "oc-called"
            kustomize_marker = temp / "kustomize-called"
            kustomize = temp / "kustomize"
            kustomize.write_text(
                f"#!/usr/bin/env bash\necho called >> {kustomize_marker!s}\nexit 1\n"
            )
            kustomize.chmod(0o755)
            oc = temp / "oc"
            oc.write_text(f"#!/usr/bin/env bash\necho called >> {marker!s}\nexit 1\n")
            oc.chmod(0o755)

            completed = subprocess.run(
                [
                    str(REPO_ROOT / "scripts/validate-openshift.sh"),
                    "--source-sha",
                    source_sha,
                    "--source-tree-sha",
                    source_tree_sha,
                    "--manifests-dir",
                    str(source),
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
            kustomize_called = kustomize_marker.exists()

        self.assertNotEqual(completed.returncode, 0)
        self.assertTrue(kustomize_called, "validation must reach the renderer")
        self.assertFalse(oc_called, "render-only failures must not contact a cluster")
        self.assertNotIn("OpenShift diagnostics", completed.stderr)

    def test_render_only_rejects_a_symlinked_candidate_config(self):
        digest = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            source, source_sha, source_tree_sha = self._clean_manifest_tree(temp)
            outside = temp / "outside.env"
            outside.write_text("MLFLOW_IMAGE=keep\n")
            params_env = source / "config/base/params.env"
            params_env.unlink()
            params_env.symlink_to(outside)
            kustomize_marker = temp / "kustomize-called"
            kustomize = temp / "kustomize"
            kustomize.write_text(
                f"#!/usr/bin/env bash\necho called >> {kustomize_marker!s}\nexit 1\n"
            )
            kustomize.chmod(0o755)

            completed = subprocess.run(
                [
                    str(REPO_ROOT / "scripts/validate-openshift.sh"),
                    "--source-sha",
                    source_sha,
                    "--source-tree-sha",
                    source_tree_sha,
                    "--manifests-dir",
                    str(source),
                    "--operator-image",
                    f"quay.io/opendatahub/mlflow-operator@{digest}",
                    "--mlflow-image",
                    f"quay.io/opendatahub/mlflow@{digest}",
                    "--render-only",
                    "--kustomize",
                    str(kustomize),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            outside_text = outside.read_text()
            kustomize_called = kustomize_marker.exists()

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("must not contain symbolic links", completed.stderr)
        self.assertEqual(outside_text, "MLFLOW_IMAGE=keep\n")
        self.assertFalse(kustomize_called)

    def test_existing_mlflow_is_rejected_before_cluster_mutation(self):
        digest = "sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            source, source_sha, source_tree_sha = self._clean_manifest_tree(temp)
            oc_log = temp / "oc.log"
            oc = temp / "oc"
            oc.write_text(
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> {oc_log!s}\n'
                'case "$*" in\n'
                '  "whoami --show-server") echo "https://api.example.com:6443" ;;\n'
                '  *"get clusteroperator service-ca"*) echo "True" ;;\n'
                '  "get namespace "*) exit 1 ;;\n'
                '  "get mlflowoperator default-mlflowoperator") exit 1 ;;\n'
                '  "get mlflow mlflow") exit 0 ;;\n'
                "  *) exit 1 ;;\n"
                "esac\n"
            )
            oc.chmod(0o755)
            kustomize = temp / "kustomize"
            kustomize.write_text("#!/usr/bin/env bash\nexit 1\n")
            kustomize.chmod(0o755)

            completed = subprocess.run(
                [
                    str(REPO_ROOT / "scripts/validate-openshift.sh"),
                    "--source-sha",
                    source_sha,
                    "--source-tree-sha",
                    source_tree_sha,
                    "--manifests-dir",
                    str(source),
                    "--operator-image",
                    f"quay.io/opendatahub/mlflow-operator@{digest}",
                    "--mlflow-image",
                    f"quay.io/opendatahub/mlflow@{digest}",
                    "--expected-api-server",
                    "https://api.example.com:6443",
                    "--namespace",
                    "mlflow-pr-test",
                    "--kustomize",
                    str(kustomize),
                    "--oc",
                    str(oc),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            calls = oc_log.read_text() if oc_log.exists() else ""

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("refusing to adopt or delete", completed.stderr)
        self.assertNotIn("create", calls)
        self.assertNotIn("apply", calls)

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


if __name__ == "__main__":
    unittest.main()
