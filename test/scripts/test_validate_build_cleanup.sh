#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TLS_CRT="$ROOT/.github/test-infra/overlays/kind/tls.crt"
TLS_KEY="$ROOT/.github/test-infra/overlays/kind/tls.key"
PARAMS_ENV="$ROOT/.github/test-infra/overlays/kind/params.env"
TMP_DIR="$(mktemp -d)"
ORIGINAL_DIR="$TMP_DIR/original"
mkdir -p "$ORIGINAL_DIR"

cp "$PARAMS_ENV" "$ORIGINAL_DIR/params.env"

tls_crt_existed=false
tls_key_existed=false
if [ -e "$TLS_CRT" ]; then
  cp "$TLS_CRT" "$ORIGINAL_DIR/tls.crt"
  tls_crt_existed=true
fi
if [ -e "$TLS_KEY" ]; then
  cp "$TLS_KEY" "$ORIGINAL_DIR/tls.key"
  tls_key_existed=true
fi

# shellcheck disable=SC2329
restore_environment() {
  cp "$ORIGINAL_DIR/params.env" "$PARAMS_ENV"
  if [ "$tls_crt_existed" = true ]; then
    cp "$ORIGINAL_DIR/tls.crt" "$TLS_CRT"
  else
    rm -f "$TLS_CRT"
  fi
  if [ "$tls_key_existed" = true ]; then
    cp "$ORIGINAL_DIR/tls.key" "$TLS_KEY"
  else
    rm -f "$TLS_KEY"
  fi
  rm -rf "$TMP_DIR"
}
trap restore_environment EXIT

printf 'sentinel certificate\n' > "$TLS_CRT"
printf 'sentinel private key\n' > "$TLS_KEY"
cp "$TLS_CRT" "$TMP_DIR/expected-tls.crt"
cp "$TLS_KEY" "$TMP_DIR/expected-tls.key"

mkdir "$TMP_DIR/bin"
for command in cat cp dirname mkdir mktemp rm rmdir; do
  ln -s "$(command -v "$command")" "$TMP_DIR/bin/$command"
done

set +e
PATH="$TMP_DIR/bin" \
  OPERATOR_IMAGE=localhost/mlflow-operator:test \
  KIND_CLUSTER_NAME=mlflow-cleanup-test \
  MLFLOW_IMAGE=localhost/mlflow@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  /bin/bash "$ROOT/scripts/validate-build.sh" operator >"$TMP_DIR/output" 2>&1
status=$?
set -e

if [ "$status" -eq 0 ]; then
  echo "expected operator validation to fail when kubectl is unavailable" >&2
  cat "$TMP_DIR/output" >&2
  exit 1
fi
grep -q 'required command not found: kubectl' "$TMP_DIR/output" || {
  cat "$TMP_DIR/output" >&2
  exit 1
}
cmp "$TMP_DIR/expected-tls.crt" "$TLS_CRT"
cmp "$TMP_DIR/expected-tls.key" "$TLS_KEY"
cmp "$ORIGINAL_DIR/params.env" "$PARAMS_ENV"

echo "✅ Early validation failure preserves pre-existing Kind TLS files"

mkdir "$TMP_DIR/failing-bin"
cat > "$TMP_DIR/failing-bin/cp" <<'EOF'
#!/bin/bash
set -euo pipefail
source_path="${1:-}"
destination=""
for arg in "$@"; do
  destination="$arg"
done
if [ "$source_path" = "$FAILING_CP_SOURCE" ]; then
  printf 'partial snapshot\n' > "$destination"
  printf 'injected incomplete params.env snapshot\n' >&2
  exit 1
fi
exec /bin/cp "$@"
EOF
chmod +x "$TMP_DIR/failing-bin/cp"

set +e
PATH="$TMP_DIR/failing-bin:$TMP_DIR/bin" \
  FAILING_CP_SOURCE="$PARAMS_ENV" \
  OPERATOR_IMAGE=localhost/mlflow-operator:test \
  KIND_CLUSTER_NAME=mlflow-cleanup-test \
  MLFLOW_IMAGE=localhost/mlflow@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  /bin/bash "$ROOT/scripts/validate-build.sh" operator >"$TMP_DIR/params-output" 2>&1
status=$?
set -e

if [ "$status" -eq 0 ]; then
  echo "expected operator validation to fail when the params.env snapshot cannot be copied" >&2
  cat "$TMP_DIR/params-output" >&2
  exit 1
fi
grep -q 'injected incomplete params.env snapshot' "$TMP_DIR/params-output" || {
  cat "$TMP_DIR/params-output" >&2
  exit 1
}
cmp "$ORIGINAL_DIR/params.env" "$PARAMS_ENV"
cmp "$TMP_DIR/expected-tls.crt" "$TLS_CRT"
cmp "$TMP_DIR/expected-tls.key" "$TLS_KEY"

echo "✅ Failed params.env snapshot does not overwrite the original"
