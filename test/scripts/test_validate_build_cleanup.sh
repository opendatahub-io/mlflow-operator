#!/usr/bin/env bash
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
ROOT="$TMP_DIR/checkout"
git init -q "$TMP_DIR/repository"
git -C "$TMP_DIR/repository" -c core.hooksPath=/dev/null -c user.name=Test -c user.email=test@example.com \
  commit -q --no-gpg-sign --allow-empty -m fixture
git -C "$TMP_DIR/repository" worktree add -q --detach "$ROOT"
[ -f "$ROOT/.git" ]
LOCK_PATH="$(git -C "$ROOT" rev-parse --absolute-git-dir)/konflux-build-simulator-tls.lock"
mkdir -p "$ROOT/scripts" "$ROOT/.github/test-infra/overlays/kind"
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
real_python="$(command -v python3)"
for command in cat cp dirname git mktemp python3 rm; do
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
[ -f "$LOCK_PATH" ]

echo "✅ Early validation failure preserves pre-existing Kind TLS files"

mkdir "$TMP_DIR/kind-bin"
for command in awk chmod grep seq tail; do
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
  *'rollout status deployment/mlflow --timeout=900s')
    if [ "${MOCK_WAIT_TERM:-0}" = 1 ]; then
      exec "$REAL_PYTHON" -c '
import os
import signal
import time

with open(os.environ["WAIT_PID_WITNESS"], "w") as witness:
    witness.write(str(os.getpid()))
os.kill(os.getppid(), signal.SIGTERM)
time.sleep(30)
'
    fi
    ;;
  *'get deployment/mlflow-operator-controller-manager'*'containers[?(@.name=="manager")].image}')
    echo "$OPERATOR_IMAGE"
    ;;
  *'get deployment/mlflow-operator-controller-manager'*'containers[?(@.name=="manager")].env[?(@.name=="MLFLOW_IMAGE")].value}')
    echo "$MLFLOW_IMAGE"
    ;;
  *'get deployment/mlflow-operator-controller-manager'*'MLFLOW_IMAGE'*)
    echo 'sidecar-image-not-the-operand'
    ;;
  *'get pods -l control-plane=controller-manager'*) echo 'manager-pod' ;;
  *'get pods -l app=mlflow'*) echo 'mlflow-pod' ;;
  *'get pod manager-pod'*'.status.phase'*) echo Running ;;
  *'get pod manager-pod'*'.status.containerStatuses[0].image'*) echo "$OPERATOR_IMAGE" ;;
  *'get pod mlflow-pod'*'.spec.containers[0].image'*) echo "$MLFLOW_IMAGE" ;;
  *'restartCount'*) echo 0 ;;
  *'.conditions['*) echo True ;;
  *'.metadata.finalizers'*) echo 'mlflow.opendatahub.io/mlflow-operator-protection' ;;
  *'.spec.endpoints[0].scheme'*|*'.spec.endpoints[0].port'*) echo https ;;
  *'.spec.endpoints[0].path'*) echo /metrics ;;
  *'.resources.limits.memory'*) echo 3Gi ;;
  *'get deployment mlflow'*'.spec.template.spec.containers[0].image'*) echo "$MLFLOW_IMAGE" ;;
esac
EOF
cat > "$TMP_DIR/kind-bin/python3" <<'EOF'
#!/bin/bash
set -euo pipefail
case "$*" in
  '-c import yaml'|'-c import kubernetes') ;;
  -|'-c import os, sys; os.replace('*) exec "$REAL_PYTHON" "$@" ;;
  *'/validate_tekton_contracts.py target-env operator')
    printf 'SIM_TARGET_IMAGE=%s\n' "$OPERATOR_IMAGE"
    printf '%s\n' SIM_TARGET_DOCKERFILE=Dockerfile SIM_TARGET_CONTEXT=. \
      SIM_TARGET_HERMETIC=false SIM_TARGET_DOCKER_PLATFORM=linux/amd64 \
      SIM_TARGET_PIPELINE_RUN=.tekton/mlflow-operator-pull-request.yaml
    ;;
  *'/deploy.py '*)
    grep -qx synthetic-kind-client-credentials "$KUBECONFIG"
    printf '%s\n' "$KUBECONFIG" > "$KUBECONFIG_WITNESS"
    "$REAL_PYTHON" - "$LOCK_PATH" <<'PYLOCK'
import fcntl
import sys

with open(sys.argv[1], "rb") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        sys.exit("the worktree TLS lock was not held during deployment")
PYLOCK
    if [ "${MOCK_DEPLOY_TERM:-0}" = 1 ]; then
      kill -TERM "$PPID"
    fi
    printf '%s\n' 'developer params change' > "$PARAMS_ENV"
    printf '%s\n' 'generated certificate' > "$TLS_CRT"
    printf '%s\n' 'generated key' > "$TLS_KEY"
    ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$TMP_DIR/kind-bin/kubectl" "$TMP_DIR/kind-bin/python3"

run_mock_kind() {
  local output="$1" overrides="${2:-$TMP_DIR/kind-bin}"
  PATH="$overrides:$TMP_DIR/kind-bin:$TMP_DIR/bin" TMPDIR="$TMP_DIR" \
    REAL_PYTHON="$real_python" KUBECONFIG_WITNESS="$TMP_DIR/kubeconfig-path" \
    WAIT_PID_WITNESS="$TMP_DIR/wait-pid" \
    LOCK_PATH="$LOCK_PATH" PARAMS_ENV="$PARAMS_ENV" TLS_CRT="$TLS_CRT" TLS_KEY="$TLS_KEY" \
    OPERATOR_IMAGE=localhost/mlflow-operator:test \
    KIND_CLUSTER_NAME=mlflow-cleanup-test \
    MLFLOW_IMAGE=localhost/mlflow@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
    /bin/bash "$ROOT/scripts/validate-build.sh" operator >"$output" 2>&1
}

ready_message='MLflowOperator and MLflow are Ready; both ServiceMonitors exist with lowercase https'
if ! run_mock_kind "$TMP_DIR/kind-output" || ! grep -qF "$ready_message" "$TMP_DIR/kind-output"; then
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

cmp "$TMP_DIR/expected-tls.crt" "$TLS_CRT"
cmp "$TMP_DIR/expected-tls.key" "$TLS_KEY"
grep -qx 'developer params change' "$PARAMS_ENV"
echo '✅ Linked worktree TLS lock protects restoration without overwriting params.env'

mkdir "$TMP_DIR/failing-bin"
cat > "$TMP_DIR/failing-bin/cp" <<'EOF'
#!/bin/bash
case "${3:-}" in
  "$TLS_CRT".restore.*) exit 1 ;;
esac
exec /bin/cp "$@"
EOF
chmod +x "$TMP_DIR/failing-bin/cp"
status=0
run_mock_kind "$TMP_DIR/restore-output" "$TMP_DIR/failing-bin" || status=$?
grep -qF "$ready_message" "$TMP_DIR/restore-output"
[ "$status" -eq 1 ]
backup_dir="$(sed -n 's/^.*TLS restoration failed; backups retained in //p' "$TMP_DIR/restore-output")"
[ -n "$backup_dir" ]
cmp "$TMP_DIR/expected-tls.crt" "$backup_dir/tls.crt"
cmp "$TMP_DIR/expected-tls.key" "$backup_dir/tls.key"
grep -qx 'generated certificate' "$TLS_CRT"
cmp "$TMP_DIR/expected-tls.key" "$TLS_KEY"
[ ! -e "$(cat "$TMP_DIR/kubeconfig-path")" ]
"$real_python" - "$LOCK_PATH" <<'PYLOCK'
import fcntl
import sys

with open(sys.argv[1], "rb") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
PYLOCK
echo '✅ A failed restore keeps TLS backups and still cleans up credentials and releases the lock'

# The mock sends TERM to the validation shell before writing the generated TLS.
cp "$TMP_DIR/expected-tls.crt" "$TLS_CRT"
status=0
MOCK_DEPLOY_TERM=1 run_mock_kind "$TMP_DIR/term-output" || status=$?
[ "$status" -eq 143 ]
grep -q 'Kind diagnostics' "$TMP_DIR/term-output"
cmp "$TMP_DIR/expected-tls.crt" "$TLS_CRT"
cmp "$TMP_DIR/expected-tls.key" "$TLS_KEY"
[ ! -e "$(cat "$TMP_DIR/kubeconfig-path")" ]
echo '✅ TERM waits for the foreground deploy helper and retains its signal status'

mkdir "$TMP_DIR/interrupt-bin"
cat > "$TMP_DIR/interrupt-bin/cp" <<'EOF'
#!/bin/bash
case "${3:-}" in
  "$TLS_CRT".restore.*) kill -HUP "$PPID" ;;
esac
exec /bin/cp "$@"
EOF
chmod +x "$TMP_DIR/interrupt-bin/cp"
status=0
MOCK_DEPLOY_TERM=1 run_mock_kind "$TMP_DIR/interrupt-output" "$TMP_DIR/interrupt-bin" || status=$?
[ "$status" -eq 143 ]
grep -q 'Kind diagnostics' "$TMP_DIR/interrupt-output"
cmp "$TMP_DIR/expected-tls.crt" "$TLS_CRT"
cmp "$TMP_DIR/expected-tls.key" "$TLS_KEY"
[ ! -e "$(cat "$TMP_DIR/kubeconfig-path")" ]
echo '✅ A repeated signal during TLS restoration cannot interrupt cleanup'

started=$SECONDS
status=0
MOCK_WAIT_TERM=1 run_mock_kind "$TMP_DIR/wait-term-output" || status=$?
[ "$status" -eq 143 ]
[ "$((SECONDS - started))" -lt 20 ]
[ -s "$TMP_DIR/wait-pid" ]
if kill -0 "$(cat "$TMP_DIR/wait-pid")" 2>/dev/null; then
  echo 'The readiness check was not reaped' >&2
  exit 1
fi
[ ! -e "$(cat "$TMP_DIR/kubeconfig-path")" ]
cmp "$TMP_DIR/expected-tls.crt" "$TLS_CRT"
cmp "$TMP_DIR/expected-tls.key" "$TLS_KEY"
echo '✅ TERM interrupts a post-deploy readiness wait and completes TLS cleanup promptly'
