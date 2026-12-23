#!/usr/bin/env bash
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
ROOT="$TMP_DIR/checkout"
mkdir -p "$ROOT/.git" "$ROOT/scripts" "$ROOT/.github/test-infra/overlays/kind"
cp "$REPO/scripts/validate-build.sh" "$ROOT/scripts/"
cp "$REPO/.github/test-infra/overlays/kind/params.env" "$ROOT/.github/test-infra/overlays/kind/"
TLS_CRT="$ROOT/.github/test-infra/overlays/kind/tls.crt"
TLS_KEY="$ROOT/.github/test-infra/overlays/kind/tls.key"
PARAMS_ENV="$ROOT/.github/test-infra/overlays/kind/params.env"
cp "$PARAMS_ENV" "$TMP_DIR/expected-params.env"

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
cmp "$TMP_DIR/expected-params.env" "$PARAMS_ENV"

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
cmp "$TMP_DIR/expected-params.env" "$PARAMS_ENV"
cmp "$TMP_DIR/expected-tls.crt" "$TLS_CRT"
cmp "$TMP_DIR/expected-tls.key" "$TLS_KEY"

echo "✅ Failed params.env snapshot does not overwrite the original"

mkdir "$TMP_DIR/kind-bin"
for command in awk chmod grep tail; do
  ln -s "$(command -v "$command")" "$TMP_DIR/bin/$command"
done
for command in kustomize envsubst openssl; do
  ln -s /usr/bin/false "$TMP_DIR/kind-bin/$command"
done
cat > "$TMP_DIR/kind-bin/kubectl" <<'EOF'
#!/bin/bash
set -euo pipefail
case "$*" in
  'config current-context') echo kind-mlflow-cleanup-test ;;
  'config view --minify --flatten --raw --context kind-mlflow-cleanup-test')
    "$REAL_PYTHON" -c 'import os, stat; mode = os.fstat(1).st_mode; assert stat.S_ISREG(mode) and stat.S_IMODE(mode) == 0o600'
    printf '%s\n' 'synthetic-kind-client-credentials'
    ;;
  'config view '*) exit 1 ;;
  *'get deployment/mlflow-operator-controller-manager'*'containers[?(@.name=="manager")].image}')
    echo "$OPERATOR_IMAGE"
    ;;
  *'get deployment/mlflow-operator-controller-manager'*'containers[?(@.name=="manager")].env[?(@.name=="MLFLOW_IMAGE")].value}')
    echo "$MLFLOW_IMAGE"
    ;;
  *'get deployment/mlflow-operator-controller-manager'*'MLFLOW_IMAGE'*)
    echo 'sidecar-image-not-the-operand'
    ;;
esac
EOF
cat > "$TMP_DIR/kind-bin/python3" <<'EOF'
#!/bin/bash
set -euo pipefail
case "$*" in
  '-c import yaml'|'-c import kubernetes') ;;
  *'/validate_tekton_contracts.py target-env operator')
    printf 'SIM_TARGET_IMAGE=%s\n' "$OPERATOR_IMAGE"
    printf '%s\n' SIM_TARGET_DOCKERFILE=Dockerfile SIM_TARGET_CONTEXT=. \
      SIM_TARGET_HERMETIC=false SIM_TARGET_DOCKER_PLATFORM=linux/amd64 \
      SIM_TARGET_PIPELINE_RUN=.tekton/mlflow-operator-pull-request.yaml
    ;;
  *'/deploy.py '*)
    grep -qx synthetic-kind-client-credentials "$KUBECONFIG"
    printf '%s\n' "$KUBECONFIG" > "$KUBECONFIG_WITNESS"
    ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$TMP_DIR/kind-bin/kubectl" "$TMP_DIR/kind-bin/python3"

real_python="$(command -v python3)"
set +e
PATH="$TMP_DIR/kind-bin:$TMP_DIR/bin" \
  REAL_PYTHON="$real_python" KUBECONFIG_WITNESS="$TMP_DIR/kubeconfig-path" \
  OPERATOR_IMAGE=localhost/mlflow-operator:test \
  KIND_CLUSTER_NAME=mlflow-cleanup-test \
  MLFLOW_IMAGE=localhost/mlflow@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  /bin/bash "$ROOT/scripts/validate-build.sh" operator >"$TMP_DIR/kind-output" 2>&1
status=$?
set -e

if [ "$status" -eq 0 ] || \
  ! grep -q 'operator configured MLflow image=' "$TMP_DIR/kind-output" || \
  ! grep -q 'no controller-manager pod found' "$TMP_DIR/kind-output"; then
  echo 'expected the fake deployment to reach the manager assertions and stop before pod checks' >&2
  grep -v synthetic-kind-client-credentials "$TMP_DIR/kind-output" >&2 || true
  exit 1
fi
[ -s "$TMP_DIR/kubeconfig-path" ]
[ ! -e "$(cat "$TMP_DIR/kubeconfig-path")" ]
if grep -q synthetic-kind-client-credentials "$TMP_DIR/kind-output"; then
  echo 'private kubeconfig data leaked to validation output' >&2
  exit 1
fi

echo '✅ Deployment receives a private kubeconfig and validates the named manager container'
