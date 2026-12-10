#!/usr/bin/env python3
"""Assert the rendered production overlay carries the candidate digests."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import yaml

REQUIRED_CRDS = {
    "mlflowoperators.components.platform.opendatahub.io",
    "mlflows.mlflow.opendatahub.io",
}


class ManifestContractError(RuntimeError):
    """Raised when the rendered overlay does not match the evidence contract."""


def load_documents(path: Path) -> list[dict[str, Any]]:
    documents = [item for item in yaml.safe_load_all(path.read_text()) if item]
    if not all(isinstance(item, dict) for item in documents):
        raise ManifestContractError(f"{path}: rendered documents must be YAML mappings")
    return documents


def assert_rendered_manifests(
    path: Path, operator_image: str, mlflow_image: str
) -> None:
    documents = load_documents(path)
    deployments = [
        item
        for item in documents
        if item.get("kind") == "Deployment"
        and item.get("metadata", {}).get("name")
        == "mlflow-operator-controller-manager"
    ]
    if len(deployments) != 1:
        raise ManifestContractError(
            f"{path}: expected exactly one mlflow-operator-controller-manager "
            f"Deployment, found {len(deployments)}"
        )
    containers = (
        deployments[0].get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("containers", [])
    )
    managers = [
        item
        for item in containers
        if isinstance(item, dict) and item.get("name") == "manager"
    ]
    if len(managers) != 1:
        raise ManifestContractError(
            f"{path}: expected exactly one manager container, found {len(managers)}"
        )
    manager = managers[0]
    if manager.get("image") != operator_image:
        raise ManifestContractError(
            "rendered operator image mismatch: "
            f"expected {operator_image}, got {manager.get('image')}"
        )
    environment = {
        item.get("name"): item.get("value")
        for item in manager.get("env", [])
        if isinstance(item, dict)
    }
    if environment.get("MLFLOW_IMAGE") != mlflow_image:
        raise ManifestContractError(
            "rendered MLFLOW_IMAGE mismatch: "
            f"expected {mlflow_image}, got {environment.get('MLFLOW_IMAGE')}"
        )
    if "ENABLE_MLFLOW_OPERATOR_MODULE_CONTROLLER" not in environment:
        raise ManifestContractError(
            "rendered operator is missing the module-controller toggle"
        )
    found_crds = {
        item.get("metadata", {}).get("name")
        for item in documents
        if item.get("kind") == "CustomResourceDefinition"
    }
    missing = REQUIRED_CRDS - found_crds
    if missing:
        raise ManifestContractError(
            f"rendered overlay is missing CRDs: {sorted(missing)}"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rendered", type=Path, required=True)
    parser.add_argument("--operator-image", required=True)
    parser.add_argument("--mlflow-image", required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        assert_rendered_manifests(
            args.rendered, args.operator_image, args.mlflow_image
        )
    except (ManifestContractError, yaml.YAMLError, OSError) as exc:
        print(f"❌ {exc}")
        return 1
    print("rendered overlay carries the candidate operator and MLflow digest")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
