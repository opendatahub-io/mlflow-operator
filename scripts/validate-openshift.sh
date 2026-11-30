#!/usr/bin/env bash
# Produce OpenShift service-CA/TLS evidence for the exact PR candidate.
#
# This deliberately runs against the production OpenShift overlay, not the
# Kind overlay. Use a disposable cluster: the overlay installs cluster-scoped
# CRDs and RBAC in addition to the validation namespace.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

die() {
  echo "❌ $*" >&2
  exit 1
}

ok() {
  echo "✅ $*"
}

info() {
  echo "   $*"
}

usage() {
  cat <<'EOF'
Usage: scripts/validate-openshift.sh [options]

Required:
  --source-sha SHA              Exact source commit being validated
  --operator-image REF          Candidate operator image pinned by @sha256 digest
  --mlflow-image REF            Intended MLflow image pinned by @sha256 digest
  --expected-api-server URL     Exact `oc whoami --show-server` value

Optional:
  --tests-image REF             Konflux tests image pinned by @sha256 digest
  --manifests-dir DIR           Tree extracted from --source-sha (default: repo root)
  --manifest-tree-sha SHA       `git rev-parse <source-sha>:config` for the archive
  --namespace NAME              Validation namespace (default: mlflow-pr-<sha12>)
  --evidence-file PATH          Evidence JSON path (default: ./openshift-evidence-<sha>.json)
  --storage-class NAME          StorageClass for the MLflow PVC
  --kustomize PATH              kustomize binary (default: kustomize)
  --oc PATH                     oc binary (default: oc)
  --render-only                 Render and assert the overlay without a cluster
  --keep                        Keep the namespace after a successful run

The command mutates the target cluster. Run it only against a disposable cluster
or an explicitly approved test cluster. It never prints kubeconfig credentials.
EOF
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

assert_nonempty_eq() {
  local label="$1" expected="$2" actual="$3"
  [ -n "$expected" ] || die "$label expected value is empty"
  [ -n "$actual" ] || die "$label actual value is absent/empty"
  [ "$expected" = "$actual" ] || die "$label mismatch: expected '$expected', got '$actual'"
  ok "$label=$actual"
}

assert_digest_ref() {
  local label="$1" value="$2"
  [[ "$value" =~ ^[^[:space:]@]+@sha256:[0-9a-f]{64}$ ]] || \
    die "$label must be pinned by an immutable sha256 digest: '$value'"
}

wait_until() {
  local label="$1" timeout="$2"
  shift 2
  local elapsed=0
  while ! "$@" >/dev/null 2>&1; do
    if [ "$elapsed" -ge "$timeout" ]; then
      die "timed out after ${timeout}s waiting for $label"
    fi
    sleep 5
    elapsed=$((elapsed + 5))
  done
  ok "$label"
}

set_env_value() {
  local path="$1" key="$2" value="$3"
  python3 - "$path" "$key" "$value" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
key, value = sys.argv[2], sys.argv[3]
lines = path.read_text().splitlines()
prefix = f"{key}="
for index, line in enumerate(lines):
    if line.startswith(prefix):
        lines[index] = f"{prefix}{value}"
        break
else:
    lines.append(f"{prefix}{value}")
path.write_text("\n".join(lines) + "\n")
PY
}

assert_rendered_manifests() {
  local rendered="$1" operator_image="$2" mlflow_image="$3"
  python3 - "$rendered" "$operator_image" "$mlflow_image" <<'PY'
import sys
from pathlib import Path
import yaml

path = Path(sys.argv[1])
operator_image, mlflow_image = sys.argv[2], sys.argv[3]
documents = [item for item in yaml.safe_load_all(path.read_text()) if item]
deployment = next(
    item for item in documents
    if item.get("kind") == "Deployment"
    and item.get("metadata", {}).get("name") == "mlflow-operator-controller-manager"
)
containers = deployment["spec"]["template"]["spec"]["containers"]
manager = next(item for item in containers if item.get("name") == "manager")
if manager.get("image") != operator_image:
    raise SystemExit(
        f"rendered operator image mismatch: expected {operator_image}, got {manager.get('image')}"
    )
environment = {
    item.get("name"): item.get("value") for item in manager.get("env", []) if isinstance(item, dict)
}
if environment.get("MLFLOW_IMAGE") != mlflow_image:
    raise SystemExit(
        "rendered MLFLOW_IMAGE mismatch: "
        f"expected {mlflow_image}, got {environment.get('MLFLOW_IMAGE')}"
    )
if "ENABLE_MLFLOW_OPERATOR_MODULE_CONTROLLER" not in environment:
    raise SystemExit("rendered operator is missing the module-controller toggle")
required_crds = {
    "mlflowoperators.components.platform.opendatahub.io",
    "mlflows.mlflow.opendatahub.io",
}
found_crds = {
    item.get("metadata", {}).get("name")
    for item in documents
    if item.get("kind") == "CustomResourceDefinition"
}
missing = required_crds - found_crds
if missing:
    raise SystemExit(f"rendered overlay is missing CRDs: {sorted(missing)}")
print("rendered OpenShift overlay carries the candidate operator and MLflow digest")
PY
  ok "rendered OpenShift overlay uses exactly the supplied image digests"
}

secret_file() {
  local namespace="$1" secret="$2" key="$3" output="$4"
  local encoded
  encoded="$("$oc_bin" -n "$namespace" get secret "$secret" -o "jsonpath={.data.${key}}")"
  [ -n "$encoded" ] || die "secret $secret has no $key data"
  python3 - "$encoded" "$output" <<'PY'
import base64
import sys
from pathlib import Path

Path(sys.argv[2]).write_bytes(base64.b64decode(sys.argv[1], validate=True))
PY
}

latest_pod() {
  local namespace="$1" selector="$2"
  "$oc_bin" -n "$namespace" get pods -l "$selector" --sort-by=.metadata.creationTimestamp \
    -o custom-columns=NAME:.metadata.name --no-headers | awk 'NF {name=$1} END {print name}'
}

assert_pod_digest() {
  local namespace="$1" selector="$2" label="$3" expected="$4"
  local pod image restarts
  pod="$(latest_pod "$namespace" "$selector")"
  [ -n "$pod" ] || die "$label pod was not found for selector $selector"
  assert_nonempty_eq "$label pod Ready" "True" \
    "$("$oc_bin" -n "$namespace" get pod "$pod" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')"
  image="$("$oc_bin" -n "$namespace" get pod "$pod" -o jsonpath='{.status.containerStatuses[0].image}')"
  assert_nonempty_eq "$label pod image" "$expected" "$image"
  restarts="$("$oc_bin" -n "$namespace" get pod "$pod" -o jsonpath='{.status.containerStatuses[0].restartCount}')"
  assert_nonempty_eq "$label pod restartCount" "0" "$restarts"
  printf '%s\n' "$pod"
}

verify_service_ca_certificate() {
  local namespace="$1" secret="$2" host="$3" ca_file="$4" workdir="$5"
  local cert_file="$workdir/$secret.crt"
  wait_until "Secret $secret is generated by service-ca" 300 \
    "$oc_bin" -n "$namespace" get secret "$secret"
  secret_file "$namespace" "$secret" "tls\.crt" "$cert_file"
  openssl verify -CAfile "$ca_file" "$cert_file" >/dev/null || \
    die "service-ca did not sign $secret for $host"
  openssl x509 -in "$cert_file" -noout -checkhost "$host" >/dev/null || \
    die "$secret certificate does not cover $host"
  ok "service-ca certificate $secret verifies for $host"
}

assert_service_monitor() {
  local namespace="$1" name="$2"
  wait_until "ServiceMonitor $name" 180 "$oc_bin" -n "$namespace" get servicemonitor "$name"
  assert_nonempty_eq "$name scheme" "https" \
    "$("$oc_bin" -n "$namespace" get servicemonitor "$name" -o jsonpath='{.spec.endpoints[0].scheme}')"
  assert_nonempty_eq "$name port" "https" \
    "$("$oc_bin" -n "$namespace" get servicemonitor "$name" -o jsonpath='{.spec.endpoints[0].port}')"
  assert_nonempty_eq "$name path" "/metrics" \
    "$("$oc_bin" -n "$namespace" get servicemonitor "$name" -o jsonpath='{.spec.endpoints[0].path}')"
}

source_sha=""
source_tree_sha=""
operator_image=""
tests_image=""
mlflow_image=""
expected_api_server=""
manifests_dir=""
namespace=""
evidence_file=""
storage_class=""
kustomize_bin="kustomize"
oc_bin="oc"
keep_resources=false
render_only=false

while [ "$#" -gt 0 ]; do
  case "$1" in
    --source-sha) source_sha="${2:?missing value}"; shift 2 ;;
    --source-tree-sha) source_tree_sha="${2:?missing value}"; shift 2 ;;
    --operator-image) operator_image="${2:?missing value}"; shift 2 ;;
    --tests-image) tests_image="${2:?missing value}"; shift 2 ;;
    --mlflow-image) mlflow_image="${2:?missing value}"; shift 2 ;;
    --expected-api-server) expected_api_server="${2:?missing value}"; shift 2 ;;
    --manifests-dir) manifests_dir="${2:?missing value}"; shift 2 ;;
    --namespace) namespace="${2:?missing value}"; shift 2 ;;
    --evidence-file) evidence_file="${2:?missing value}"; shift 2 ;;
    --storage-class) storage_class="${2:?missing value}"; shift 2 ;;
    --kustomize) kustomize_bin="${2:?missing value}"; shift 2 ;;
    --oc) oc_bin="${2:?missing value}"; shift 2 ;;
    --render-only) render_only=true; shift ;;
    --keep) keep_resources=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
done

[ -n "$source_sha" ] || die "--source-sha is required"
[ -n "$operator_image" ] || die "--operator-image is required"
[ -n "$mlflow_image" ] || die "--mlflow-image is required"
if [ "$render_only" = false ]; then
  [ -n "$expected_api_server" ] || die "--expected-api-server is required"
fi
[[ "$source_sha" =~ ^[0-9a-f]{40}$ ]] || die "--source-sha must be 40 lowercase hex characters"
assert_digest_ref "--operator-image" "$operator_image"
assert_digest_ref "--mlflow-image" "$mlflow_image"
if [ -n "$tests_image" ]; then
  assert_digest_ref "--tests-image" "$tests_image"
fi
[[ "$source_tree_sha" =~ ^[0-9a-f]{40}$ || -z "$source_tree_sha" ]] || \
  die "--source-tree-sha must be 40 lowercase hex characters"

manifests_dir="${manifests_dir:-$ROOT}"
namespace="${namespace:-mlflow-pr-${source_sha:0:12}}"
evidence_file="${evidence_file:-$ROOT/openshift-evidence-${source_sha}.json}"

require_command python3
require_command "$kustomize_bin"
require_command openssl
if [ "$render_only" = false ]; then
  require_command "$oc_bin"
fi
python3 -c 'import yaml' >/dev/null 2>&1 || \
  die "PyYAML is required: python3 -m pip install pyyaml==6.0.3"

if [ -z "$source_tree_sha" ]; then
  source_tree_sha="$(git -C "$manifests_dir" rev-parse "$source_sha:config" 2>/dev/null || true)"
fi
[ -n "$source_tree_sha" ] || die "could not resolve config tree for $source_sha"
if [ "$manifests_dir" = "$ROOT" ]; then
  actual_head="$(git -C "$ROOT" rev-parse HEAD)"
  [ "$actual_head" = "$source_sha" ] || \
    die "checkout is $actual_head, expected source commit $source_sha; do not use uncommitted evidence"
  git -C "$ROOT" diff --quiet -- config || \
    die "config/ has uncommitted changes; evidence must use the exact source commit"
fi
[ -d "$manifests_dir/config/overlays/openshift" ] || \
  die "manifests directory does not contain config/overlays/openshift: $manifests_dir"

if [ "$render_only" = false ]; then
  actual_server="$("$oc_bin" whoami --show-server)"
  assert_nonempty_eq "OpenShift API server" "$expected_api_server" "$actual_server"

  service_ca_available="$("$oc_bin" get clusteroperator service-ca -o jsonpath='{.status.conditions[?(@.type=="Available")].status}' 2>/dev/null || true)"
  assert_nonempty_eq "service-ca ClusterOperator Available" "True" "$service_ca_available"

  if "$oc_bin" get namespace "$namespace" >/dev/null 2>&1; then
    die "namespace already exists; choose a disposable namespace: $namespace"
  fi
  if "$oc_bin" get mlflowoperator default-mlflowoperator >/dev/null 2>&1; then
    die "cluster already has default-mlflowoperator; refusing to reuse a shared cluster"
  fi
fi

workdir="$(mktemp -d)"
success=false
operator_pod=""
mlflow_pod=""

cleanup() {
  local status=$?
  trap - EXIT
  if [ "$status" -ne 0 ]; then
    echo "=== OpenShift diagnostics (namespace $namespace) ===" >&2
    "$oc_bin" -n "$namespace" get deployment,pods,svc,servicemonitor,secret,configmap -o wide >&2 2>&1 || true
    "$oc_bin" get mlflowoperator default-mlflowoperator -o yaml >&2 2>&1 || true
    "$oc_bin" get mlflow mlflow -o yaml >&2 2>&1 || true
    "$oc_bin" -n "$namespace" get events --sort-by=.lastTimestamp >&2 2>&1 | tail -n 80 || true
    "$oc_bin" -n "$namespace" logs deployment/mlflow-operator-controller-manager --tail=150 >&2 2>&1 || true
    "$oc_bin" -n "$namespace" logs deployment/mlflow --tail=150 >&2 2>&1 || true
    echo "Validation resources were kept for debugging in namespace $namespace." >&2
  elif [ "$success" = true ] && [ "$keep_resources" = false ] && [ "$render_only" = false ]; then
    "$oc_bin" delete mlflow mlflow --ignore-not-found --timeout=300s >/dev/null 2>&1 || true
    "$oc_bin" delete mlflowoperator default-mlflowoperator --ignore-not-found --timeout=300s >/dev/null 2>&1 || true
    "$oc_bin" delete namespace "$namespace" --ignore-not-found --timeout=600s >/dev/null 2>&1 || true
  fi
  rm -rf "$workdir"
  exit "$status"
}
trap cleanup EXIT

echo "=== Rendering the source-commit OpenShift overlay ==="
cp -R "$manifests_dir/config" "$workdir/config"
set_env_value "$workdir/config/base/params.env" "MLFLOW_OPERATOR_IMAGE" "$operator_image"
set_env_value "$workdir/config/base/params.env" "MLFLOW_IMAGE" "$mlflow_image"
mkdir -p "$workdir/overlay"
cat > "$workdir/overlay/kustomization.yaml" <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: $namespace
resources:
  - ../config/overlays/openshift
EOF
rendered="$workdir/rendered.yaml"
"$kustomize_bin" build "$workdir/overlay" > "$rendered"
assert_rendered_manifests "$rendered" "$operator_image" "$mlflow_image"
if [ "$render_only" = true ]; then
  success=true
  ok "OpenShift overlay rendered successfully without contacting a cluster"
  exit 0
fi

echo "=== Applying the OpenShift overlay to $actual_server ==="
"$oc_bin" create namespace "$namespace" >/dev/null
"$oc_bin" label namespace "$namespace" \
  app.kubernetes.io/part-of=mlflow-operator-validation \
  mlflow-operator-validation=true --overwrite >/dev/null
"$oc_bin" apply -f "$rendered"
"$oc_bin" wait --for=condition=Established --timeout=300s \
  crd/mlflowoperators.components.platform.opendatahub.io \
  crd/mlflows.mlflow.opendatahub.io \
  crd/mlflowconfigs.mlflow.kubeflow.org \
  crd/servicemonitors.monitoring.coreos.com >/dev/null
ok "required CRDs are Established"

ca_configmap="openshift-service-ca.crt"
wait_until "service-ca CA ConfigMap $ca_configmap" 300 \
  "$oc_bin" -n "$namespace" get configmap "$ca_configmap"
ca_pem="$("$oc_bin" -n "$namespace" get configmap "$ca_configmap" -o 'jsonpath={.data.service-ca\.crt}')"
[ -n "$ca_pem" ] || die "$ca_configmap does not contain service-ca.crt"
ca_file="$workdir/service-ca.crt"
printf '%s\n' "$ca_pem" > "$ca_file"

wait_until "operator Deployment rollout" 600 \
  "$oc_bin" -n "$namespace" rollout status deployment/mlflow-operator-controller-manager --timeout=10s
operator_deployment_image="$("$oc_bin" -n "$namespace" get deployment/mlflow-operator-controller-manager -o jsonpath='{.spec.template.spec.containers[?(@.name=="manager")].image}')"
assert_nonempty_eq "operator Deployment image" "$operator_image" "$operator_deployment_image"
operator_pod="$(assert_pod_digest "$namespace" "control-plane=controller-manager" "operator" "$operator_image" | tail -n 1)"

echo "=== Enabling the MLflowOperator module controller ==="
"$oc_bin" -n "$namespace" set env deployment/mlflow-operator-controller-manager \
  ENABLE_MLFLOW_OPERATOR_MODULE_CONTROLLER=true \
  APPLICATIONS_NAMESPACE="$namespace" >/dev/null
wait_until "operator Deployment rollout after module-controller enablement" 600 \
  "$oc_bin" -n "$namespace" rollout status deployment/mlflow-operator-controller-manager --timeout=10s
assert_nonempty_eq "operator configured MLflow image" "$mlflow_image" \
  "$("$oc_bin" -n "$namespace" get deployment/mlflow-operator-controller-manager -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="MLFLOW_IMAGE")].value}')"
operator_pod="$(assert_pod_digest "$namespace" "control-plane=controller-manager" "operator" "$operator_image" | tail -n 1)"

"$oc_bin" apply -f - <<'EOF'
apiVersion: components.platform.opendatahub.io/v1alpha1
kind: MLflowOperator
metadata:
  name: default-mlflowoperator
spec:
  gatewayName: data-science-gateway
  sectionTitle: OpenShift MLflow Validation
EOF
wait_until "MLflowOperator Ready" 300 \
  "$oc_bin" wait --for=condition=Ready mlflowoperator/default-mlflowoperator --timeout=10s

echo "=== Creating the MLflow instance without a CR image override ==="
if [ -n "$storage_class" ]; then
  storage_class_line="    storageClassName: $storage_class"
else
  storage_class_line=""
fi
cat > "$workdir/mlflow.yaml" <<EOF
apiVersion: mlflow.opendatahub.io/v1
kind: MLflow
metadata:
  name: mlflow
spec:
  replicas: 1
  migration:
    mode: Automatic
  resources:
    requests:
      cpu: 500m
      memory: 1Gi
    limits:
      cpu: "2"
      memory: 3Gi
  storage:
    accessModes:
      - ReadWriteOnce
$storage_class_line
    resources:
      requests:
        storage: 5Gi
  backendStoreUri: sqlite:////mlflow/mlflow.db
  registryStoreUri: sqlite:////mlflow/mlflow.db
  artifactsDestination: file:///mlflow/artifacts
  serveArtifacts: true
EOF
if [ -n "$storage_class_line" ]; then
  # Avoid a blank line when no StorageClass was supplied.
  python3 - "$workdir/mlflow.yaml" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
path.write_text("\n".join(line for line in path.read_text().splitlines() if line) + "\n")
PY
fi
"$oc_bin" apply -f "$workdir/mlflow.yaml"

wait_until "MLflow Deployment creation" 600 \
  "$oc_bin" -n "$namespace" get deployment mlflow
wait_until "MLflow Deployment rollout" 900 \
  "$oc_bin" -n "$namespace" rollout status deployment/mlflow --timeout=10s
wait_until "MLflow Available" 300 \
  "$oc_bin" wait --for=condition=Available mlflow/mlflow --timeout=10s
assert_nonempty_eq "MLflow MLflowOperatorReady" "True" \
  "$("$oc_bin" get mlflow mlflow -o jsonpath='{.status.conditions[?(@.type=="MLflowOperatorReady")].status}')"
mlflow_cr_image="$("$oc_bin" get mlflow mlflow -o jsonpath='{.spec.image.image}' 2>/dev/null || true)"
[ -z "$mlflow_cr_image" ] || die "MLflow CR must not override the operator MLflow image: '$mlflow_cr_image'"
ok "MLflow CR leaves the operand image to the operator configuration"
mlflow_deployment_image="$("$oc_bin" -n "$namespace" get deployment mlflow -o jsonpath='{.spec.template.spec.containers[?(@.name=="mlflow")].image}')"
assert_nonempty_eq "MLflow Deployment image" "$mlflow_image" "$mlflow_deployment_image"
mlflow_pod="$(assert_pod_digest "$namespace" "app=mlflow" "MLflow" "$mlflow_image" | tail -n 1)"

echo "=== Verifying OpenShift service-CA TLS and ServiceMonitors ==="
verify_service_ca_certificate "$namespace" "controller-manager-metrics-tls" \
  "mlflow-operator-controller-manager-metrics-service.$namespace.svc" "$ca_file" "$workdir"
verify_service_ca_certificate "$namespace" "mlflow-tls" \
  "mlflow.$namespace.svc" "$ca_file" "$workdir"
assert_service_monitor "$namespace" "mlflow-operator-controller-manager-metrics-monitor"
assert_service_monitor "$namespace" "mlflow-metrics-monitor"

mkdir -p "$(dirname "$evidence_file")"
ocp_version="$("$oc_bin" version -o json 2>/dev/null | python3 -c 'import json,sys; data=json.load(sys.stdin); print(data.get("openshiftVersion") or data.get("releaseClientVersion") or "unknown")')"
kubernetes_version="$("$oc_bin" version -o json 2>/dev/null | python3 -c 'import json,sys; data=json.load(sys.stdin); print(data.get("kubernetesVersion") or "unknown")')"
recorded_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
python3 - "$evidence_file" "$recorded_at" "$actual_server" "$ocp_version" \
  "$kubernetes_version" "$source_sha" "$source_tree_sha" "$operator_image" \
  "$tests_image" "$mlflow_image" "$namespace" "$operator_pod" "$mlflow_pod" <<'PY'
import json
import sys
from pathlib import Path

(
    output,
    recorded_at,
    api_server,
    ocp_version,
    kubernetes_version,
    source_sha,
    source_tree_sha,
    operator_image,
    tests_image,
    mlflow_image,
    namespace,
    operator_pod,
    mlflow_pod,
) = sys.argv[1:]
document = {
    "schemaVersion": 1,
    "result": "passed",
    "recordedAt": recorded_at,
    "sourceSha": source_sha,
    "manifestTreeSha": source_tree_sha,
    "cluster": {
        "apiServer": api_server,
        "openshiftVersion": ocp_version,
        "kubernetesVersion": kubernetes_version,
    },
    "images": {
        "operator": operator_image,
        "tests": tests_image or None,
        "mlflow": mlflow_image,
    },
    "namespace": namespace,
    "pods": {"operator": operator_pod, "mlflow": mlflow_pod},
    "serviceCA": {
        "clusterOperatorAvailable": True,
        "caConfigMap": "openshift-service-ca.crt",
        "verifiedCertificates": [
            "controller-manager-metrics-tls",
            "mlflow-tls",
        ],
    },
    "serviceMonitors": [
        "mlflow-operator-controller-manager-metrics-monitor",
        "mlflow-metrics-monitor",
    ],
    "conditions": {
        "mlflowOperatorReady": True,
        "mlflowAvailable": True,
        "mlflowOperatorReadyCondition": True,
    },
}
Path(output).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
PY

success=true
ok "OpenShift evidence written to $evidence_file"
info "Record this artifact with the PR; do not enable the required summary before it passes."
