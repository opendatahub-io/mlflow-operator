#!/usr/bin/env bash
# Regression tests for the PR build merge-gate summary.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$ROOT/scripts/summarize-pr-build.sh"
output="$(mktemp)"
trap 'rm -f "$output"' EXIT

run_case() {
  local expected="$1" name="$2"
  shift 2
  local status=0
  env \
    CHECK_SKIP=success \
    SKIP=false \
    REASON='' \
    RESOLVE=success \
    STATIC=success \
    HERMETIC=success \
    OPERATOR_IMAGE=success \
    TESTS_IMAGE=success \
    OPERATOR_KIND=success \
    PROVENANCE=success \
    OPERATOR_AVAILABLE=true \
    TESTS_AVAILABLE=true \
    EVENT_NAME=pull_request \
    "$@" \
    "$SCRIPT" >"$output" 2>&1 || status=$?
  if [ "$status" -ne "$expected" ]; then
    echo "FAIL: $name: expected exit $expected, got $status" >&2
    cat "$output" >&2
    exit 1
  fi
  echo "PASS: $name"
}

run_case 0 "all required jobs passed"
run_case 0 "documentation-only skip" \
  SKIP=true REASON=documentation-only \
  RESOLVE=skipped STATIC=skipped HERMETIC=skipped OPERATOR_IMAGE=skipped \
  TESTS_IMAGE=skipped OPERATOR_KIND=skipped PROVENANCE=skipped
run_case 1 "leaky skip" SKIP=true TESTS_IMAGE=failure
run_case 1 "failed static gate" STATIC=failure
run_case 1 "empty skip decision" SKIP=
run_case 1 "failed provenance" PROVENANCE=failure
run_case 0 "manual dispatch skips PR-only provenance" \
  EVENT_NAME=workflow_dispatch PROVENANCE=skipped
run_case 0 "repository has no separate tests target" \
  TESTS_AVAILABLE=false TESTS_IMAGE=skipped
run_case 1 "unexpected tests result" TESTS_AVAILABLE=false TESTS_IMAGE=success

echo "✅ PR build summary regression tests passed"
