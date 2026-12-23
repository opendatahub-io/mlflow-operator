#!/usr/bin/env bash
# Validate untrusted workflow_dispatch inputs before the evidence job uses them.
set -euo pipefail

die() {
  echo "❌ $*" >&2
  exit 1
}

assert_dns1123_label() {
  local name="$1" value="$2"
  if [ "${#value}" -gt 63 ] || \
    [[ ! "$value" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]]; then
    die "$name must be a DNS-1123 label (1-63 lowercase alphanumeric or '-' characters): '$value'"
  fi
}

assert_digest_ref() {
  local name="$1" value="$2"
  [[ "$value" =~ ^[^[:space:]@]+@sha256:[0-9a-f]{64}$ ]] || \
    die "$name must be pinned by an immutable sha256 digest: '$value'"
}

assert_trusted_image() {
  local name="$1" value="$2"
  assert_digest_ref "$name" "$value"
  case "$value" in
    "$trusted_registry"/*) ;;
    *) die "$name must come from the trusted registry '$trusted_registry': '$value'" ;;
  esac
}

source_sha="${SOURCE_SHA:-}"
source_repository="${SOURCE_REPOSITORY:-}"
operator_image="${OPERATOR_IMAGE:-}"
tests_image="${TESTS_IMAGE:-}"
mlflow_image="${MLFLOW_IMAGE:-}"
expected_api_server="${EXPECTED_API_SERVER:-}"
namespace="${NAMESPACE:-}"
storage_class="${STORAGE_CLASS:-}"
overlay="${OVERLAY:-openshift}"
trusted_registry="${TRUSTED_REGISTRY:-quay.io/opendatahub}"
trusted_registry="${trusted_registry%/}"

[[ "$source_sha" =~ ^[0-9a-f]{40}$ ]] || \
  die "SOURCE_SHA must be 40 lowercase hex characters"
[[ "$source_repository" =~ ^https://github\.com/[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*(\.git)?$ ]] || \
  die "SOURCE_REPOSITORY must be a GitHub HTTPS repository URL"
[[ "$trusted_registry" =~ ^[^[:space:]@]+$ ]] || \
  die "TRUSTED_REGISTRY must be a registry/path without whitespace or a digest"
[[ "$expected_api_server" =~ ^[^[:space:]]+$ ]] || \
  die "EXPECTED_API_SERVER must be a non-empty URL without whitespace"

assert_trusted_image "OPERATOR_IMAGE" "$operator_image"
assert_trusted_image "MLFLOW_IMAGE" "$mlflow_image"
# The protected ODH workflow requires both roles; local operator-only evidence may omit tests.
if [ "${GITHUB_REPOSITORY:-}" = opendatahub-io/mlflow-operator ] || [ -n "$tests_image" ]; then
  assert_trusted_image "TESTS_IMAGE" "$tests_image"
fi
assert_dns1123_label "NAMESPACE" "$namespace"
assert_dns1123_label "OVERLAY" "$overlay"
if [ -n "$storage_class" ]; then
  assert_dns1123_label "STORAGE_CLASS" "$storage_class"
fi

echo "✅ OpenShift evidence inputs are valid"
