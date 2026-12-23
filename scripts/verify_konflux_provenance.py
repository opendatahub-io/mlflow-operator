#!/usr/bin/env python3
"""Verify that Konflux published the image built from the checked-out SHA.

The PipelineRun's commit-addressed tag, or its output image when no additional
tag is declared, is resolved to an OCI manifest digest. The registry attestation
for that digest is checked against the PipelineRun contract and pull-request
source revision. Images are always consumed by digest, not trusted by tag alone.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import validate_tekton_contracts as contracts


SHA_RE = contracts.SOURCE_SHA_PATTERN
DSSE_MEDIA_TYPE = "application/vnd.dsse.envelope.v1+json"
SLSA_PROVENANCE_TYPES = {
    "https://slsa.dev/provenance/v0.2",
    "https://slsa.dev/provenance/v1",
}


class ProvenanceError(RuntimeError):
    """Raised when an image or attestation does not match the expected source."""


class ProvenanceNotReady(ProvenanceError):
    """Raised when the registry has not published the image or attestation yet."""


def fail(message: str) -> None:
    raise ProvenanceError(message)


def fail_not_ready(message: str) -> None:
    raise ProvenanceNotReady(message)


def normalize_repository_url(value: str) -> str:
    normalized = value.strip().rstrip("/")
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    return normalized


def run_command(
    arguments: list[str], *, not_ready: bool = False, deadline: float | None = None
) -> bytes:
    timeout = 300 if deadline is None else min(300, deadline - time.monotonic())
    if timeout <= 0:
        fail_not_ready(f"no time left to run {arguments[0]}")
    try:
        completed = subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        fail(f"required command is not installed: {arguments[0]}")
    except subprocess.TimeoutExpired as exc:
        fail_not_ready(
            f"command timed out after {exc.timeout:g}s: {' '.join(arguments)}"
        )
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        message = (
            f"command failed ({' '.join(arguments)}): "
            f"{stderr or f'exit status {completed.returncode}'}"
        )
        if not_ready:
            fail_not_ready(message)
        fail(message)
    return completed.stdout


def resolve_tag_digest(
    image_reference: str, skopeo: str, *, deadline: float | None = None
) -> str:
    raw_manifest = run_command(
        [skopeo, "inspect", "--raw", f"docker://{image_reference}"],
        not_ready=True,
        deadline=deadline,
    )
    try:
        manifest = json.loads(raw_manifest)
    except json.JSONDecodeError as exc:
        fail(f"{image_reference}: registry returned invalid JSON: {exc}")
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 2:
        fail(f"{image_reference}: registry returned an unsupported manifest")
    return f"sha256:{hashlib.sha256(raw_manifest).hexdigest()}"


def fetch_attestations(
    image_repository: str, image_digest: str, skopeo: str, *, deadline: float | None = None
) -> list[dict[str, Any]]:
    attestation_reference = attestation_tag(image_repository, image_digest)
    with tempfile.TemporaryDirectory(prefix="konflux-attestation-") as temp_dir:
        run_command(
            [
                skopeo,
                "copy",
                "--retry-times",
                "3",
                f"docker://{attestation_reference}",
                f"dir:{temp_dir}",
            ],
            not_ready=True,
            deadline=deadline,
        )
        manifest_path = Path(temp_dir, "manifest.json")
        if not manifest_path.is_file():
            fail(f"{attestation_reference}: skopeo did not write an OCI manifest")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            fail(f"{attestation_reference}: invalid attestation manifest: {exc}")
        layers = require_mapping(manifest, "manifest").get("layers")
        if not isinstance(layers, list):
            fail(f"{attestation_reference}: expected an attestation manifest layer list")
        envelope_layers = [
            layer
            for layer in layers
            if isinstance(layer, dict) and layer.get("mediaType") == DSSE_MEDIA_TYPE
        ]
        if not envelope_layers:
            fail(f"{attestation_reference}: no DSSE envelope layers found")
        envelopes: list[dict[str, Any]] = []
        for layer in envelope_layers:
            layer_digest = str(layer.get("digest", ""))
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", layer_digest):
                fail(f"{attestation_reference}: DSSE layer has no valid sha256 digest")
            blob_path = Path(temp_dir, layer_digest.removeprefix("sha256:"))
            if not blob_path.is_file():
                fail(f"{attestation_reference}: DSSE layer blob is missing")
            blob = blob_path.read_bytes()
            actual_digest = f"sha256:{hashlib.sha256(blob).hexdigest()}"
            if actual_digest != layer_digest:
                fail(
                    f"{attestation_reference}: DSSE layer digest mismatch: "
                    f"expected {layer_digest}, got {actual_digest}"
                )
            try:
                envelope = json.loads(blob)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                fail(f"{attestation_reference}: invalid DSSE envelope: {exc}")
            if not isinstance(envelope, dict):
                fail(f"{attestation_reference}: DSSE envelope is not a JSON object")
            envelopes.append(envelope)
        return envelopes


def attestation_tag(image_repository: str, image_digest: str) -> str:
    digest_hex = image_digest.removeprefix("sha256:")
    return f"{image_repository}:sha256-{digest_hex}.att"


def optional_attested_commit_sha(statement: dict[str, Any]) -> str:
    try:
        return attested_commit_sha(statement)
    except ProvenanceError:
        return ""


def ensure_attestation_published(
    image_repository: str, image_digest: str, skopeo: str, *, deadline: float | None = None
) -> None:
    reference = attestation_tag(image_repository, image_digest)
    run_command(
        [skopeo, "inspect", "--raw", f"docker://{reference}"],
        not_ready=True,
        deadline=deadline,
    )


def attested_commit_sha(statement: dict[str, Any]) -> str:
    predicate = require_mapping(statement.get("predicate"), "predicate")
    invocation = require_mapping(predicate.get("invocation"), "predicate.invocation")
    environment = require_mapping(
        invocation.get("environment"), "invocation.environment"
    )
    annotations = require_mapping(
        environment.get("annotations"), "invocation.environment.annotations"
    )
    return str(annotations.get("build.appstudio.redhat.com/commit_sha") or "")


def reject_stale_mutable_tag(
    image_reference: str,
    statements: list[dict[str, Any]],
    source_sha: str,
) -> None:
    attested = {
        sha
        for statement in statements
        if (sha := optional_attested_commit_sha(statement))
    }
    if source_sha in attested:
        return
    previous = sorted(sha for sha in attested if SHA_RE.fullmatch(sha))
    if previous:
        fail_not_ready(
            f"{image_reference} still resolves to attested revision(s) "
            f"{previous}; waiting for {source_sha}"
        )


def decode_statement(envelope: dict[str, Any]) -> dict[str, Any]:
    if envelope.get("payloadType") != "application/vnd.in-toto+json":
        fail(f"unexpected attestation payloadType: {envelope.get('payloadType')!r}")
    signatures = envelope.get("signatures")
    if not isinstance(signatures, list) or not signatures:
        fail("attestation has no signatures")
    for signature in signatures:
        if not isinstance(signature, dict) or not signature.get("sig"):
            fail("attestation contains an empty signature")
    payload = envelope.get("payload")
    if not isinstance(payload, str) or not payload:
        fail("attestation payload is empty")
    try:
        statement_bytes = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        fail(f"attestation payload is not valid base64: {exc}")
    try:
        statement = json.loads(statement_bytes)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        fail(f"attestation payload is not valid JSON: {exc}")
    if not isinstance(statement, dict):
        fail("attestation payload is not a JSON object")
    return statement


def parse_json_documents(raw_output: bytes, label: str) -> list[Any]:
    try:
        text = raw_output.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail(f"{label} emitted non-UTF-8 output: {exc}")

    decoder = json.JSONDecoder()
    documents: list[Any] = []
    position = 0
    while True:
        while position < len(text) and text[position].isspace():
            position += 1
        if position >= len(text):
            break
        try:
            document, position = decoder.raw_decode(text, position)
        except json.JSONDecodeError as exc:
            fail(f"{label} emitted invalid JSON at offset {position}: {exc}")
        documents.append(document)
    if not documents:
        fail(f"{label} emitted no JSON documents")
    return documents


def decode_verified_envelopes(raw_output: bytes) -> list[dict[str, Any]]:
    envelopes: list[dict[str, Any]] = []
    for document in parse_json_documents(raw_output, "cosign"):
        if isinstance(document, dict):
            envelopes.append(document)
        elif isinstance(document, list) and all(
            isinstance(item, dict) for item in document
        ):
            envelopes.extend(document)
        else:
            fail("cosign emitted an unexpected verified-attestation document")
    if not envelopes:
        fail("cosign emitted no verified attestation envelopes")
    return envelopes


def require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        fail(f"attestation {label} is not an object")
    return value


def assert_equal(label: str, expected: Any, actual: Any) -> None:
    if actual != expected:
        fail(f"{label} mismatch: expected {expected!r}, got {actual!r}")


def validate_statement(
    statement: dict[str, Any],
    target: dict[str, Any],
    image_digest: str,
    source_sha: str,
    source_repository: str,
    repository: str,
    base_ref: str,
    pull_request: int | None,
) -> dict[str, Any]:
    statement_type = statement.get("_type")
    if not isinstance(statement_type, str) or not statement_type.startswith(
        "https://in-toto.io/Statement/"
    ):
        fail(f"unexpected in-toto statement type: {statement_type!r}")
    predicate_type = statement.get("predicateType")
    if predicate_type not in SLSA_PROVENANCE_TYPES:
        fail(f"unexpected provenance predicate type: {predicate_type!r}")

    image_repository = str(target["imageRepository"])
    subject_digests: set[str] = set()
    subject_names: set[str] = set()
    for subject in statement.get("subject") or []:
        if not isinstance(subject, dict):
            continue
        subject_name = str(subject.get("name", ""))
        subject_names.add(subject_name)
        digest = require_mapping(subject.get("digest"), "subject.digest")
        if digest.get("sha256"):
            subject_digests.add(f"sha256:{digest['sha256']}")
    if image_digest not in subject_digests:
        fail(
            f"{image_repository}: resolved digest {image_digest} is not an "
            f"attestation subject: {sorted(subject_digests)}"
        )
    if subject_names != {image_repository}:
        fail(
            f"{image_repository}: attestation subjects name unexpected repositories: "
            f"{sorted(subject_names)}"
        )

    predicate = require_mapping(statement.get("predicate"), "predicate")
    invocation = require_mapping(predicate.get("invocation"), "predicate.invocation")
    annotations = require_mapping(
        require_mapping(invocation.get("environment"), "invocation.environment").get(
            "annotations"
        ),
        "invocation.environment.annotations",
    )
    params = require_mapping(invocation.get("parameters"), "invocation.parameters")
    canonical_repository = normalize_repository_url(f"https://github.com/{repository}")
    normalized_source_repository = normalize_repository_url(source_repository)

    assert_equal(
        "build.appstudio.redhat.com/commit_sha",
        source_sha,
        annotations.get("build.appstudio.redhat.com/commit_sha"),
    )
    assert_equal(
        "build.appstudio.openshift.io/repo",
        f"{canonical_repository}?rev={source_sha}",
        annotations.get("build.appstudio.openshift.io/repo"),
    )
    assert_equal(
        "build.appstudio.redhat.com/target_branch",
        base_ref,
        annotations.get("build.appstudio.redhat.com/target_branch"),
    )
    assert_equal(
        "pipelinesascode.tekton.dev/sha",
        source_sha,
        annotations.get("pipelinesascode.tekton.dev/sha"),
    )
    assert_equal(
        "pipelinesascode.tekton.dev/repo-url",
        canonical_repository,
        normalize_repository_url(
            str(annotations.get("pipelinesascode.tekton.dev/repo-url", ""))
        ),
    )
    assert_equal(
        "pipelinesascode.tekton.dev/source-repo-url",
        normalized_source_repository,
        normalize_repository_url(
            str(annotations.get("pipelinesascode.tekton.dev/source-repo-url", ""))
        ),
    )
    assert_equal("revision", source_sha, params.get("revision"))
    assert_equal(
        "git-url",
        normalized_source_repository,
        normalize_repository_url(str(params.get("git-url", ""))),
    )
    assert_equal(
        "output-image",
        contracts.expand_output_image(target["image"], source_sha),
        params.get("output-image"),
    )
    assert_equal("dockerfile", target["declaredDockerfile"], params.get("dockerfile"))
    assert_equal("path-context", target["declaredContext"], params.get("path-context"))
    assert_equal("hermetic", target["hermetic"], str(params.get("hermetic", "false")))
    assert_equal(
        "build-platforms", target["platforms"], params.get("build-platforms")
    )
    commit_tag = target.get("commitTag")
    expected_commit_tag = (
        str(commit_tag).replace("{{revision}}", source_sha) if commit_tag else None
    )
    additional_tags = params.get("additional-tags")
    if expected_commit_tag is not None and (
        not isinstance(additional_tags, list)
        or expected_commit_tag not in additional_tags
    ):
        fail(
            f"attestation is missing the commit-addressed tag {expected_commit_tag!r}: "
            f"{additional_tags!r}"
        )

    if pull_request is not None:
        assert_equal(
            "build.appstudio.redhat.com/pull_request_number",
            str(pull_request),
            str(annotations.get("build.appstudio.redhat.com/pull_request_number")),
        )
        assert_equal(
            "pipelinesascode.tekton.dev/pull-request",
            str(pull_request),
            str(annotations.get("pipelinesascode.tekton.dev/pull-request")),
        )
        assert_equal(
            "pipelinesascode.tekton.dev/event-type",
            "pull_request",
            annotations.get("pipelinesascode.tekton.dev/event-type"),
        )

    return {
        "commitSha": annotations.get("build.appstudio.redhat.com/commit_sha"),
        "pullRequest": annotations.get("build.appstudio.redhat.com/pull_request_number"),
        "targetBranch": annotations.get("build.appstudio.redhat.com/target_branch"),
        "sourceRepository": normalized_source_repository,
        "sourceRevision": params.get("revision"),
        "dockerfile": params.get("dockerfile"),
        "context": params.get("path-context"),
        "outputImage": params.get("output-image"),
        "subjectDigests": sorted(subject_digests),
    }


def select_matching_envelope(
    envelopes: list[dict[str, Any]],
    target: dict[str, Any],
    image_digest: str,
    source_sha: str,
    source_repository: str,
    repository: str,
    base_ref: str,
    pull_request: int | None,
    *,
    signature_verified: bool,
    mutable_reference: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    failures: list[str] = []
    decoded: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for envelope in envelopes:
        try:
            statement = decode_statement(envelope)
        except ProvenanceError as exc:
            if not signature_verified:
                raise
            failures.append(str(exc))
        else:
            decoded.append((envelope, statement))
    if mutable_reference is not None:
        reject_stale_mutable_tag(
            mutable_reference, [statement for _, statement in decoded], source_sha
        )

    for envelope, statement in decoded:
        try:
            verified = validate_statement(
                statement,
                target,
                image_digest,
                source_sha,
                source_repository,
                repository,
                base_ref,
                pull_request,
            )
        except ProvenanceError as exc:
            failures.append(str(exc))
            continue
        return envelope, verified
    source = "cosign-verified attestation" if signature_verified else "registry attestation"
    fail(
        f"no {source} matched the expected build: " + "; ".join(failures)
    )


def verify_with_cosign(
    image_reference: str,
    public_key: str,
    cosign: str,
    *,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    output = run_command(
        [
            cosign,
            "verify-attestation",
            "--key",
            public_key,
            "--output=text",
            "--type",
            "slsaprovenance",
            # Konflux's private signing infrastructure does not publish every
            # attestation to the public Rekor log. The trusted-key signature is
            # still verified; transparency-log inclusion is tracked separately.
            "--insecure-ignore-tlog=true",
            # Konflux publishes the legacy DSSE layer under the .att tag.
            "--new-bundle-format=false",
            image_reference,
        ],
        deadline=deadline,
    )
    return decode_verified_envelopes(output)


def verify_role(
    role: str,
    target: dict[str, Any],
    source_sha: str,
    source_repository: str,
    repository: str,
    base_ref: str,
    pull_request: int | None,
    skopeo: str,
    cosign: str | None,
    cosign_public_key: str | None,
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    commit_tag = target.get("commitTag")
    if commit_tag:
        tag = str(commit_tag).replace("{{revision}}", source_sha)
        image_reference = f"{target['imageRepository']}:{tag}"
    else:
        image_reference = contracts.expand_output_image(target["image"], source_sha)
    digest = resolve_tag_digest(image_reference, skopeo, deadline=deadline)
    image_by_digest = f"{target['imageRepository']}@{digest}"
    signature_verified = bool(cosign_public_key)
    if signature_verified:
        if not cosign:
            fail("--cosign-public-key requires a cosign executable")
        ensure_attestation_published(
            str(target["imageRepository"]), digest, skopeo, deadline=deadline
        )
        envelopes = verify_with_cosign(
            image_by_digest, cosign_public_key, cosign, deadline=deadline
        )
    else:
        envelopes = fetch_attestations(
            str(target["imageRepository"]), digest, skopeo, deadline=deadline
        )
    envelope, verified = select_matching_envelope(
        envelopes,
        target,
        digest,
        source_sha,
        source_repository,
        repository,
        base_ref,
        pull_request,
        signature_verified=signature_verified,
        mutable_reference=image_reference if commit_tag is None else None,
    )

    result = {
        "role": role,
        "pipelineRun": target["pipelineRun"],
        "tag": image_reference,
        "image": image_by_digest,
        "digest": digest,
        "attestationKeyIds": [
            item.get("keyid")
            for item in envelope.get("signatures", [])
            if isinstance(item, dict)
        ],
        "signatureCryptographicallyVerified": signature_verified,
        "provenanceClaimsVerified": signature_verified,
        "verificationSource": (
            "cosign-verified-payload"
            if signature_verified
            else "registry-attestation-unverified"
        ),
        "transparencyLogVerified": False,
        **verified,
    }
    print(
        f"✅ {role}: {image_by_digest} matches revision {source_sha} "
        f"(PR {pull_request if pull_request is not None else 'n/a'})"
    )
    if not signature_verified:
        print(
            "   ℹ️ Provenance claims came from the registry response, but no public "
            "key was supplied to authenticate that payload",
            file=sys.stderr,
        )
    return result


def retry(
    operation: Callable[[], dict[str, Any]],
    deadline: float | None,
    poll_seconds: int,
    label: str,
) -> dict[str, Any]:
    attempt = 0
    last_error: ProvenanceNotReady | None = None
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            detail = f": {last_error}" if last_error else " before verification could start"
            raise ProvenanceNotReady(
                f"{label}: publish wait budget exhausted{detail}"
            ) from last_error
        attempt += 1
        try:
            return operation()
        except ProvenanceNotReady as exc:
            if deadline is None:
                raise
            last_error = exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                continue
            delay = min(poll_seconds, remaining)
            print(
                f"   … {label} not ready (attempt {attempt}): {exc}; retrying in "
                f"{delay:g}s",
                file=sys.stderr,
            )
            time.sleep(delay)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--role", choices=("operator", "tests"))
    selection.add_argument("--all", action="store_true")
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--source-repository", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument(
        "--base-ref", help="expected PR base branch; --all also requires trigger coverage"
    )
    parser.add_argument("--pull-request", type=int)
    parser.add_argument(
        "--wait-seconds", type=int, default=0,
        help="shared publish/retry budget across roles; 0 runs each role once",
    )
    parser.add_argument("--poll-seconds", type=int, default=30)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--skopeo", default="skopeo")
    parser.add_argument("--cosign")
    parser.add_argument("--cosign-public-key")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    source_sha = args.source_sha.lower()
    if not SHA_RE.fullmatch(source_sha):
        print(f"source SHA must be 40 hexadecimal characters: {args.source_sha!r}", file=sys.stderr)
        return 1
    if args.wait_seconds < 0 or args.poll_seconds <= 0:
        print("wait-seconds must be >= 0 and poll-seconds must be > 0", file=sys.stderr)
        return 1
    if args.cosign_public_key and not Path(args.cosign_public_key).is_file():
        print(f"cosign public key does not exist: {args.cosign_public_key}", file=sys.stderr)
        return 1

    try:
        base_ref = args.base_ref or os.environ.get("GITHUB_BASE_REF") or "main"
        # A role-specific inspection must not depend on another role's trigger.
        targets = contracts.resolve_targets(base_ref=base_ref if args.all else None)
        roles = sorted(targets) if args.all else [args.role]
        results: dict[str, Any] = {}
        deadline = time.monotonic() + args.wait_seconds if args.wait_seconds else None
        for role in roles:
            target = targets[role]
            results[role] = retry(
                lambda role=role, target=target: verify_role(
                    role,
                    target,
                    source_sha,
                    args.source_repository,
                    args.repository,
                    base_ref,
                    args.pull_request,
                    args.skopeo,
                    args.cosign,
                    args.cosign_public_key,
                    deadline=deadline,
                ),
                deadline,
                args.poll_seconds,
                role,
            )
    except (ProvenanceError, SystemExit) as exc:
        if isinstance(exc, ProvenanceError):
            print(f"❌ {exc}", file=sys.stderr)
        return 1

    document = {
        "schemaVersion": 1,
        "sourceSha": source_sha,
        "sourceRepository": normalize_repository_url(args.source_repository),
        "repository": args.repository,
        "baseRef": base_ref,
        "pullRequest": args.pull_request,
        "roles": results,
    }
    rendered = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
        os.chmod(args.output, 0o644)
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
