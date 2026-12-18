#!/usr/bin/env bash
# Merge-gate summary for .github/workflows/pr-build-validation.yml.
set -euo pipefail

fail() {
  echo "❌ $*"
  exit 1
}

require_result() {
  local name="$1" actual="$2" expected="$3"
  if [ "$actual" != "$expected" ]; then
    fail "$name was '$actual'; expected '$expected'."
  fi
}

describe_signature() {
  case "${1:-}" in
    true) echo "cosign-verified" ;;
    false) echo "unverified registry payload" ;;
    "") echo "not available" ;;
    *) echo "$1" ;;
  esac
}

echo "## Konflux Build Simulation Results"
echo ""

check_skip="${CHECK_SKIP:-}"
skip="${SKIP:-}"
operator_available="${OPERATOR_AVAILABLE:-}"
tests_available="${TESTS_AVAILABLE:-}"

require_result "Skip evaluation" "$check_skip" "success"

results=(
  "${RESOLVE:-}"
  "${STATIC:-}"
  "${HERMETIC:-}"
  "${OPERATOR_IMAGE:-}"
  "${TESTS_IMAGE:-}"
  "${OPERATOR_KIND:-}"
  "${PROVENANCE:-}"
)

if [ "$skip" = "true" ]; then
  for result in "${results[@]}"; do
    require_result "Skipped validation job" "$result" "skipped"
  done
  echo "✅ Validation not required: ${REASON:-explicit skip}"
  exit 0
fi

if [ "$skip" != "false" ]; then
  fail "Skip decision was neither true nor false ('${skip:-empty}'); refusing to report success."
fi

case "$operator_available" in
  true|false) ;;
  *) fail "Operator target availability must be true or false ('${operator_available:-empty}')." ;;
esac
case "$tests_available" in
  true|false) ;;
  *) fail "Tests target availability must be true or false ('${tests_available:-empty}')." ;;
esac

echo "| Phase | Result |"
echo "|-------|--------|"
echo "| Konflux Targets | ${RESOLVE:-} |"
echo "| Static Contracts | ${STATIC:-} |"
echo "| Hermetic Preflight | ${HERMETIC:-} |"
echo "| Operator Image | ${OPERATOR_IMAGE:-} |"
echo "| MLflow Tests Image | ${TESTS_IMAGE:-} |"
echo "| Operator Integration (Kind) | ${OPERATOR_KIND:-} |"
echo "| Konflux Image Provenance | ${PROVENANCE:-} |"
echo "| Provenance Operator Image | ${PROVENANCE_OPERATOR_IMAGE:-not available} |"
echo "| Provenance Tests Image | ${PROVENANCE_TESTS_IMAGE:-not available} |"
echo "| Provenance Signatures | operator: $(describe_signature "${PROVENANCE_OPERATOR_SIGNATURE:-}"); tests: $(describe_signature "${PROVENANCE_TESTS_SIGNATURE:-}") |"
echo ""

require_result "Konflux target resolution" "$RESOLVE" "success"
require_result "Static contracts" "$STATIC" "success"
require_result "Hermetic preflight" "$HERMETIC" "success"
require_result "Operator integration" "$OPERATOR_KIND" "success"

if [ "$operator_available" = "true" ]; then
  require_result "Operator image build" "$OPERATOR_IMAGE" "success"
else
  require_result "Operator image build" "$OPERATOR_IMAGE" "skipped"
fi

if [ "$tests_available" = "true" ]; then
  require_result "MLflow tests image build" "$TESTS_IMAGE" "success"
else
  require_result "MLflow tests image build" "$TESTS_IMAGE" "skipped"
fi

case "${EVENT_NAME:-}" in
  pull_request)
    require_result "Konflux provenance" "$PROVENANCE" "success"
    ;;
  workflow_dispatch)
    require_result "Konflux provenance" "$PROVENANCE" "skipped"
    ;;
  *)
    fail "Unexpected event '${EVENT_NAME:-empty}'; refusing to report success."
    ;;
esac

echo "✅ All validations passed."
