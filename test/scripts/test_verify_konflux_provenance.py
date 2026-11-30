"""Regression tests for Konflux image-provenance verification."""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts/verify_konflux_provenance.py"
SPEC = importlib.util.spec_from_file_location("verify_konflux_provenance", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


SOURCE_SHA = "a" * 40
SOURCE_REPOSITORY = "https://github.com/example-org/mlflow-operator.git"
REPOSITORY = "opendatahub-io/mlflow-operator"
IMAGE_REPOSITORY = "quay.io/opendatahub/mlflow-operator"
IMAGE_DIGEST = "sha256:" + "b" * 64
TARGET = {
    "pipelineRun": ".tekton/mlflow-operator-pull-request.yaml",
    "imageRepository": IMAGE_REPOSITORY,
    "image": f"{IMAGE_REPOSITORY}:odh-pr",
    "commitTag": "odh-pr-{{revision}}",
    "declaredDockerfile": "Dockerfile",
    "declaredContext": ".",
    "hermetic": "false",
    "platforms": ["linux/x86_64"],
}


def statement() -> dict:
    return {
        "_type": "https://in-toto.io/Statement/v0.1",
        "predicateType": "https://slsa.dev/provenance/v0.2",
        "subject": [
            {
                "name": IMAGE_REPOSITORY,
                "digest": {"sha256": IMAGE_DIGEST.removeprefix("sha256:")},
            }
        ],
        "predicate": {
            "invocation": {
                "environment": {
                    "annotations": {
                        "build.appstudio.openshift.io/repo": (
                            f"https://github.com/{REPOSITORY}?rev={SOURCE_SHA}"
                        ),
                        "build.appstudio.redhat.com/commit_sha": SOURCE_SHA,
                        "build.appstudio.redhat.com/pull_request_number": "290",
                        "build.appstudio.redhat.com/target_branch": "main",
                        "pipelinesascode.tekton.dev/event-type": "pull_request",
                        "pipelinesascode.tekton.dev/pull-request": "290",
                        "pipelinesascode.tekton.dev/repo-url": (
                            f"https://github.com/{REPOSITORY}"
                        ),
                        "pipelinesascode.tekton.dev/sha": SOURCE_SHA,
                        "pipelinesascode.tekton.dev/source-repo-url": SOURCE_REPOSITORY,
                    }
                },
                "parameters": {
                    "additional-tags": [f"odh-pr-{SOURCE_SHA}"],
                    "build-platforms": ["linux/x86_64"],
                    "dockerfile": "Dockerfile",
                    "git-url": SOURCE_REPOSITORY,
                    "hermetic": "false",
                    "output-image": f"{IMAGE_REPOSITORY}:odh-pr",
                    "path-context": ".",
                    "revision": SOURCE_SHA,
                },
            }
        },
    }


class StatementTest(unittest.TestCase):
    def _validate(self, document: dict) -> dict:
        return MODULE.validate_statement(
            document,
            TARGET,
            IMAGE_DIGEST,
            SOURCE_SHA,
            SOURCE_REPOSITORY,
            REPOSITORY,
            "main",
            290,
        )

    def test_matching_statement_passes(self):
        result = self._validate(statement())

        self.assertEqual(result["commitSha"], SOURCE_SHA)
        self.assertEqual(result["sourceRevision"], SOURCE_SHA)
        self.assertEqual(result["sourceRepository"], SOURCE_REPOSITORY.removesuffix(".git"))

    def test_resolved_digest_must_be_a_subject(self):
        changed = statement()
        changed["subject"][0]["digest"]["sha256"] = "c" * 64
        with self.assertRaises(MODULE.ProvenanceError):
            self._validate(changed)

    def test_revision_must_match_checked_out_sha(self):
        changed = statement()
        changed["predicate"]["invocation"]["parameters"]["revision"] = "main"

        with self.assertRaises(MODULE.ProvenanceError):
            self._validate(changed)

    def test_source_repository_must_match(self):
        changed = statement()
        changed["predicate"]["invocation"]["parameters"]["git-url"] = (
            "https://github.com/opendatahub-io/mlflow-operator"
        )

        with self.assertRaises(MODULE.ProvenanceError):
            self._validate(changed)

    def test_pull_request_number_must_match(self):
        changed = statement()
        changed["predicate"]["invocation"]["environment"]["annotations"][
            "build.appstudio.redhat.com/pull_request_number"
        ] = "291"

        with self.assertRaises(MODULE.ProvenanceError):
            self._validate(changed)

    def test_commit_addressed_tag_must_be_attested(self):
        changed = statement()
        changed["predicate"]["invocation"]["parameters"]["additional-tags"] = ["odh-pr"]

        with self.assertRaises(MODULE.ProvenanceError):
            self._validate(changed)

    def test_platform_subjects_are_allowed(self):
        document = statement()
        document["subject"].extend(
            [
                {
                    "name": IMAGE_REPOSITORY,
                    "digest": {"sha256": "c" * 64},
                },
                {
                    "name": IMAGE_REPOSITORY,
                    "digest": {"sha256": "d" * 64},
                },
            ]
        )

        result = self._validate(document)

        self.assertIn(IMAGE_DIGEST, result["subjectDigests"])

    def test_retry_stops_immediately_on_a_provenance_mismatch(self):
        calls = 0

        def operation():
            nonlocal calls
            calls += 1
            raise MODULE.ProvenanceError("mismatch")

        with self.assertRaises(MODULE.ProvenanceError):
            MODULE.retry(operation, wait_seconds=1800, poll_seconds=1, label="test")

        self.assertEqual(calls, 1)

    def test_decoded_dsse_statement(self):
        payload = base64.b64encode(json.dumps(statement()).encode()).decode()
        envelope = {
            "payloadType": "application/vnd.in-toto+json",
            "payload": payload,
            "signatures": [{"keyid": "key", "sig": "c2ln"}],
        }

        self.assertEqual(MODULE.decode_statement(envelope)["subject"], statement()["subject"])

    def test_unsigned_envelope_is_rejected(self):
        envelope = {
            "payloadType": "application/vnd.in-toto+json",
            "payload": base64.b64encode(b"{}").decode(),
            "signatures": [],
        }

        with self.assertRaises(MODULE.ProvenanceError):
            MODULE.decode_statement(envelope)

    def test_cosign_uses_the_trusted_key_for_private_konflux_attestations(self):
        with mock.patch.object(MODULE, "run_command") as run:
            MODULE.verify_with_cosign(
                f"{IMAGE_REPOSITORY}@{IMAGE_DIGEST}",
                "/tmp/cosign.pub",
                "/tmp/cosign",
            )

        arguments = run.call_args.args[0]
        self.assertIn("--key", arguments)
        self.assertIn("--insecure-ignore-tlog=true", arguments)
        self.assertIn("--new-bundle-format=false", arguments)
        self.assertNotIn("--platform", arguments)


if __name__ == "__main__":
    unittest.main()
