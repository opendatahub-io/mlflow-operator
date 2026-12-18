"""Regression tests for deploy.py overlay configuration scoping."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / ".github/actions/deploy/deploy.py"
SPEC = importlib.util.spec_from_file_location("deploy", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

ORIGINAL_PARAMS = (
    "MLFLOW_IMAGE=quay.io/opendatahub/mlflow:configured\n"
    "MLFLOW_OPERATOR_IMAGE=localhost/mlflow-operator:configured\n"
    "NAMESPACE=configured\n"
    "mlflow-url=https://configured.example.com\n"
)


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return values


class DeployOverlayScopeTest(unittest.TestCase):
    def test_explicit_image_override_is_scoped_to_one_render(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            kind_overlay = root / ".github/test-infra/overlays/kind"
            kind_overlay.mkdir(parents=True)
            params_env = kind_overlay / "params.env"
            params_env.write_text(ORIGINAL_PARAMS)

            args = SimpleNamespace(
                namespace="opendatahub",
                s3_endpoint="http://minio-service.opendatahub.svc.cluster.local:9000",
                artifact_storage="file",
                seaweedfs_tls=False,
                postgres_host="postgres-service.opendatahub.svc.cluster.local",
                postgres_sslmode="disable",
                postgres_tls=False,
                mlflow_image="localhost/mlflow:custom",
                mlflow_operator_image="localhost/mlflow-operator:test",
                mlflow_url="",
            )
            deployer = MODULE.MLflowDeployer(args)
            deployer.repo_root = root
            deployer.ci_test_infra_root = root / ".github/test-infra"
            deployer.generate_tls_certificates = lambda: None

            rendered: list[dict[str, str]] = []

            def fake_run_command(command, description=None, **kwargs):
                if description == "Deploying MLflow operator":
                    overlay = next((root / ".github/test-infra/overlays").glob(
                        "kind-render-*/params.env"
                    ))
                    rendered.append(read_env(overlay))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            deployer.run_command = fake_run_command

            deployer.deploy_mlflow_operator()
            args.mlflow_image = None
            deployer.deploy_mlflow_operator()

            self.assertEqual(rendered[0]["MLFLOW_IMAGE"], "localhost/mlflow:custom")
            self.assertEqual(
                rendered[1]["MLFLOW_IMAGE"],
                "quay.io/opendatahub/mlflow:configured",
            )
            self.assertEqual(
                params_env.read_text(), ORIGINAL_PARAMS,
                "deploy.py must not rewrite the checkout's params.env",
            )
            self.assertEqual(
                list((root / ".github/test-infra/overlays").glob("kind-render-*")),
                [],
            )


if __name__ == "__main__":
    unittest.main()
