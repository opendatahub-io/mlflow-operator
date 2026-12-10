"""Regression tests for the rendered OpenShift manifest assertions."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
import unittest

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts/assert_openshift_manifests.py"
SPEC = importlib.util.spec_from_file_location("assert_openshift_manifests", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

OPERATOR_IMAGE = "quay.io/example/mlflow-operator@sha256:" + "a" * 64
MLFLOW_IMAGE = "quay.io/example/mlflow@sha256:" + "b" * 64


def documents() -> list[dict]:
    return [
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "mlflow-operator-controller-manager"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "manager",
                                "image": OPERATOR_IMAGE,
                                "env": [
                                    {"name": "MLFLOW_IMAGE", "value": MLFLOW_IMAGE},
                                    {
                                        "name": "ENABLE_MLFLOW_OPERATOR_MODULE_CONTROLLER",
                                        "value": "false",
                                    },
                                ],
                            }
                        ]
                    }
                }
            },
        },
        {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "mlflowoperators.components.platform.opendatahub.io"},
        },
        {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "mlflows.mlflow.opendatahub.io"},
        },
    ]


class RenderedManifestTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name, "rendered.yaml")

    def tearDown(self):
        self.temp_dir.cleanup()

    def write(self, value: list[dict]) -> None:
        self.path.write_text(yaml.safe_dump_all(value, sort_keys=False))

    def test_matching_digests_and_crds_pass(self):
        self.write(documents())

        MODULE.assert_rendered_manifests(
            self.path, OPERATOR_IMAGE, MLFLOW_IMAGE
        )

    def test_wrong_operator_digest_is_rejected(self):
        value = documents()
        value[0]["spec"]["template"]["spec"]["containers"][0]["image"] = (
            "quay.io/example/mlflow-operator:latest"
        )
        self.write(value)

        with self.assertRaisesRegex(MODULE.ManifestContractError, "operator image"):
            MODULE.assert_rendered_manifests(
                self.path, OPERATOR_IMAGE, MLFLOW_IMAGE
            )

    def test_missing_mlflow_digest_is_rejected(self):
        value = documents()
        environment = value[0]["spec"]["template"]["spec"]["containers"][0]["env"]
        environment[0]["value"] = "quay.io/example/mlflow:latest"
        self.write(value)

        with self.assertRaisesRegex(MODULE.ManifestContractError, "MLFLOW_IMAGE"):
            MODULE.assert_rendered_manifests(
                self.path, OPERATOR_IMAGE, MLFLOW_IMAGE
            )

    def test_missing_crd_is_rejected(self):
        value = documents()[:2]
        self.write(value)

        with self.assertRaisesRegex(MODULE.ManifestContractError, "missing CRDs"):
            MODULE.assert_rendered_manifests(
                self.path, OPERATOR_IMAGE, MLFLOW_IMAGE
            )


if __name__ == "__main__":
    unittest.main()
