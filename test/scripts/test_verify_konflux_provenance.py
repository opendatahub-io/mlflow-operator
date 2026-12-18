"""Regression tests for Konflux image-provenance verification."""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
import subprocess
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


def envelope(document: dict | None = None) -> dict:
    payload = base64.b64encode(
        json.dumps(document or statement()).encode()
    ).decode()
    return {
        "payloadType": "application/vnd.in-toto+json",
        "payload": payload,
        "signatures": [{"keyid": "key", "sig": "c2ln"}],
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

    def _select(self, envelopes: list[dict]) -> tuple[dict, dict]:
        return MODULE.select_verified_envelope(
            envelopes,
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

    def test_retry_continues_while_the_attestation_is_not_ready(self):
        calls = 0

        def operation():
            nonlocal calls
            calls += 1
            if calls < 3:
                raise MODULE.ProvenanceNotReady("not published yet")
            return {"ready": True}

        with mock.patch.object(MODULE.time, "sleep"):
            result = MODULE.retry(
                operation, wait_seconds=10, poll_seconds=1, label="test"
            )

        self.assertEqual(result, {"ready": True})
        self.assertEqual(calls, 3)

    def test_retry_does_not_start_an_attempt_past_the_deadline(self):
        calls = 0

        def operation():
            nonlocal calls
            calls += 1
            raise MODULE.ProvenanceNotReady("not published yet")

        with (
            mock.patch.object(
                MODULE.time, "monotonic", side_effect=[0.0, 0.0, 10.0]
            ),
            mock.patch.object(MODULE.time, "sleep") as sleep,
        ):
            with self.assertRaises(MODULE.ProvenanceNotReady):
                MODULE.retry(operation, wait_seconds=10, poll_seconds=30, label="test")

        self.assertEqual(calls, 1)
        sleep.assert_called_once_with(10)

    def test_retry_keeps_the_initial_attempt_when_waiting_is_disabled(self):
        calls = 0

        def operation():
            nonlocal calls
            calls += 1
            raise MODULE.ProvenanceNotReady("not published yet")

        with (
            mock.patch.object(MODULE.time, "monotonic", side_effect=[0.0, 10.0]),
            mock.patch.object(MODULE.time, "sleep") as sleep,
        ):
            with self.assertRaises(MODULE.ProvenanceNotReady):
                MODULE.retry(operation, wait_seconds=0, poll_seconds=30, label="test")

        self.assertEqual(calls, 1)
        sleep.assert_not_called()

    def test_decoded_dsse_statement(self):
        self.assertEqual(
            MODULE.decode_statement(envelope())["subject"], statement()["subject"]
        )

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
            run.return_value = (json.dumps(envelope()) + "\n").encode()
            envelopes = MODULE.verify_with_cosign(
                f"{IMAGE_REPOSITORY}@{IMAGE_DIGEST}",
                "/tmp/cosign.pub",
                "/tmp/cosign",
            )

        arguments = run.call_args.args[0]
        self.assertEqual(envelopes, [envelope()])
        self.assertIn("--key", arguments)
        self.assertIn("--output=text", arguments)
        self.assertIn("--insecure-ignore-tlog=true", arguments)
        self.assertIn("--new-bundle-format=false", arguments)
        self.assertNotIn("--platform", arguments)

    def test_cosign_output_can_contain_multiple_envelopes(self):
        second = envelope()
        second["signatures"] = [{"keyid": "second", "sig": "c2ln"}]
        raw = (json.dumps(envelope()) + "\n" + json.dumps(second) + "\n").encode()

        self.assertEqual(MODULE.decode_verified_envelopes(raw), [envelope(), second])

    @mock.patch.object(
        MODULE.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(["skopeo"], 300),
    )
    def test_command_timeout_is_retryable_and_diagnostic(self, run):
        with self.assertRaisesRegex(MODULE.ProvenanceNotReady, "timed out after 300s"):
            MODULE.run_command(["skopeo", "inspect"], not_ready=True)

        run.assert_called_once()

    def test_verified_cosign_envelope_supplies_provenance_claims(self):
        selected, result = self._select([envelope()])

        self.assertEqual(selected, envelope())
        self.assertEqual(result["sourceRevision"], SOURCE_SHA)

    def test_verified_cosign_envelope_must_match_the_expected_source(self):
        changed = statement()
        changed["predicate"]["invocation"]["parameters"]["revision"] = "main"

        with self.assertRaises(MODULE.ProvenanceError):
            self._select([envelope(changed)])

    def test_auxiliary_attestation_without_commit_metadata_does_not_block_selection(self):
        auxiliary = statement()
        del auxiliary["predicate"]["invocation"]["environment"]

        selected, result = self._select([envelope(auxiliary), envelope()])

        self.assertEqual(selected, envelope())
        self.assertEqual(result["sourceRevision"], SOURCE_SHA)

    @mock.patch.object(MODULE, "run_command")
    def test_attestation_presence_uses_the_legacy_att_tag(self, run_command):
        MODULE.ensure_attestation_published(IMAGE_REPOSITORY, IMAGE_DIGEST, "/tmp/skopeo")

        arguments = run_command.call_args.args[0]
        self.assertEqual(arguments[:3], ["/tmp/skopeo", "inspect", "--raw"])
        self.assertIn(":sha256-" + "b" * 64 + ".att", arguments[3])
        self.assertTrue(run_command.call_args.kwargs["not_ready"])

    @mock.patch.object(MODULE, "resolve_tag_digest", return_value=IMAGE_DIGEST)
    @mock.patch.object(MODULE, "fetch_attestation")
    @mock.patch.object(MODULE, "ensure_attestation_published")
    @mock.patch.object(
        MODULE, "verify_with_cosign", return_value=[envelope()]
    )
    def test_verify_role_uses_the_cosign_verified_payload(
        self,
        verify_with_cosign,
        ensure_attestation_published,
        fetch_attestation,
        resolve_tag_digest,
    ):
        result = MODULE.verify_role(
            "operator",
            TARGET,
            SOURCE_SHA,
            SOURCE_REPOSITORY,
            REPOSITORY,
            "main",
            290,
            "/tmp/skopeo",
            "/tmp/cosign",
            "/tmp/cosign.pub",
        )

        verify_with_cosign.assert_called_once()
        ensure_attestation_published.assert_called_once_with(
            IMAGE_REPOSITORY, IMAGE_DIGEST, "/tmp/skopeo"
        )
        fetch_attestation.assert_not_called()
        resolve_tag_digest.assert_called_once()
        self.assertTrue(result["signatureCryptographicallyVerified"])
        self.assertTrue(result["provenanceClaimsVerified"])
        self.assertEqual(result["verificationSource"], "cosign-verified-payload")

    @mock.patch.object(MODULE, "resolve_tag_digest", return_value=IMAGE_DIGEST)
    @mock.patch.object(MODULE, "fetch_attestation", return_value=envelope())
    def test_verify_role_marks_registry_only_claims_unverified(
        self, fetch_attestation, resolve_tag_digest
    ):
        result = MODULE.verify_role(
            "operator",
            TARGET,
            SOURCE_SHA,
            SOURCE_REPOSITORY,
            REPOSITORY,
            "main",
            290,
            "/tmp/skopeo",
            None,
            None,
        )

        fetch_attestation.assert_called_once()
        resolve_tag_digest.assert_called_once()
        self.assertFalse(result["signatureCryptographicallyVerified"])
        self.assertFalse(result["provenanceClaimsVerified"])
        self.assertEqual(
            result["verificationSource"], "registry-attestation-unverified"
        )

    @mock.patch.object(MODULE, "resolve_tag_digest", return_value=IMAGE_DIGEST)
    @mock.patch.object(MODULE, "fetch_attestation", return_value=envelope())
    def test_verify_role_without_commit_tag_resolves_the_output_image(
        self, fetch_attestation, resolve_tag_digest
    ):
        target = dict(TARGET)
        target["commitTag"] = None

        MODULE.verify_role(
            "operator",
            target,
            SOURCE_SHA,
            SOURCE_REPOSITORY,
            REPOSITORY,
            "main",
            290,
            "/tmp/skopeo",
            None,
            None,
        )

        resolve_tag_digest.assert_called_once_with(TARGET["image"], "/tmp/skopeo")
        fetch_attestation.assert_called_once()

    @mock.patch.object(MODULE, "resolve_tag_digest", return_value=IMAGE_DIGEST)
    @mock.patch.object(MODULE, "fetch_attestation")
    def test_verify_role_without_commit_tag_waits_for_a_stale_output_image(
        self, fetch_attestation, resolve_tag_digest
    ):
        target = dict(TARGET)
        target["commitTag"] = None
        old_sha = "e" * 40
        old = statement()
        old["predicate"]["invocation"]["environment"]["annotations"][
            "build.appstudio.redhat.com/commit_sha"
        ] = old_sha
        old["predicate"]["invocation"]["parameters"]["revision"] = old_sha
        old["predicate"]["invocation"]["parameters"]["additional-tags"] = [
            f"odh-pr-{old_sha}"
        ]
        fetch_attestation.return_value = envelope(old)

        with self.assertRaisesRegex(
            MODULE.ProvenanceNotReady, "still resolves to attested revision"
        ):
            MODULE.verify_role(
                "operator",
                target,
                SOURCE_SHA,
                SOURCE_REPOSITORY,
                REPOSITORY,
                "main",
                290,
                "/tmp/skopeo",
                None,
                None,
            )

    @mock.patch.object(MODULE, "resolve_tag_digest", return_value=IMAGE_DIGEST)
    @mock.patch.object(MODULE, "ensure_attestation_published")
    @mock.patch.object(MODULE, "verify_with_cosign")
    def test_signed_verification_waits_for_a_stale_output_image(
        self, verify_with_cosign, ensure_attestation_published, resolve_tag_digest
    ):
        target = dict(TARGET)
        target["commitTag"] = None
        old_sha = "e" * 40
        old = statement()
        old["predicate"]["invocation"]["environment"]["annotations"][
            "build.appstudio.redhat.com/commit_sha"
        ] = old_sha
        verify_with_cosign.return_value = [envelope(old)]

        with self.assertRaisesRegex(
            MODULE.ProvenanceNotReady, "still resolves to attested revision"
        ):
            MODULE.verify_role(
                "operator",
                target,
                SOURCE_SHA,
                SOURCE_REPOSITORY,
                REPOSITORY,
                "main",
                290,
                "/tmp/skopeo",
                "/tmp/cosign",
                "/tmp/cosign.pub",
            )

        ensure_attestation_published.assert_called_once_with(
            IMAGE_REPOSITORY, IMAGE_DIGEST, "/tmp/skopeo"
        )


if __name__ == "__main__":
    unittest.main()
