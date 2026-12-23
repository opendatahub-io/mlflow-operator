# MLflow Operator

Kubernetes operator for managing MLflow deployments.

## Project Structure

This project was generated using [Kubebuilder](https://book.kubebuilder.io/) v4.10.1.

## Resources

### MLflow (mlflow.opendatahub.io/v1)

The MLflow custom resource is **cluster-scoped**, meaning it can be created without specifying a namespace and is accessible across the entire cluster.
`spec.serviceAccountAnnotations` is applied to every operator-created ServiceAccount (main, garbage collection, and trace archival when those workloads exist) so cloud workload identity (for example AWS IRSA) can be configured without static access keys.
`spec.env` and `spec.envFrom` are rendered into the MLflow Deployment and the garbage collection, trace-archival, and SQL trace-rollup CronJobs.

### MLflowOperator (components.platform.opendatahub.io/v1alpha1)

The `MLflowOperator` custom resource is a **cluster-scoped singleton module CR** named `default-mlflowoperator`. It exists to carry platform-level MLflow module state and status during the ODH modularization handoff. The new in-repo `MLflowOperator` controller path is guarded by the `ENABLE_MLFLOW_OPERATOR_MODULE_CONTROLLER` rollout toggle and should stay disabled by default until the coordinating ODH module-handler change is ready. When that toggle is enabled, startup waits up to `MLFLOW_OPERATOR_MODULE_CONTROLLER_CRD_WAIT_TIMEOUT` for the `MLflowOperator` CRD and fails startup if the timeout expires, so explicit enablement never silently skips controller registration. Its status condition item schema intentionally mirrors the ODH platform operator condition shape, including optional `severity` and `lastHeartbeatTime`, so the shared handoff CR stays wire-compatible while both sides are rolling out.
`APPLICATIONS_NAMESPACE` remains a Deployment/startup input for the operator itself and is not projected through the `MLflowOperator` CR spec, so cache scope and namespace-scoped RBAC stay aligned with the live operand target namespace.

### MLflowConfig (mlflow.kubeflow.org/v1)

The MLflowConfig custom resource is **namespace-scoped**, allowing Kubernetes namespace owners to override the default artifact storage configuration for their namespace.
For security, `spec.artifactRootSecret` is fixed to `mlflow-artifact-connection` via CEL validation.
Its CRD is vendored in this repo at `config/crd/mlflow.kubeflow.org_mlflowconfigs.yaml` and should be refreshed from the `mlflow-kubernetes-plugins` repository when the upstream schema changes.
The vendored upstream schema also requires `spec.artifactRootPath` to be relative and forbids `..` path segments.

### Namespace RBAC Controller

The namespace RBAC controller is a **dedicated reconciliation loop** that watches cluster-wide Namespace objects labeled `opendatahub.io/global-mlflow-workspace: <MLFLOW_CR_NAME>` and reconciles `odh-group-mlflow-view` and `odh-group-mlflow-edit` RoleBindings in each. Subjects are read from the platform Auth CR (`services.platform.opendatahub.io/v1alpha1`) via unstructured client to avoid importing the ODH platform API module. The controller path is guarded by the `ENABLE_NAMESPACE_RBAC` rollout toggle (default `false`). When enabled, startup checks for the Auth CRD via the discovery API and fails if it is absent, so explicit enablement never silently skips controller registration. RoleBindings are owned by the MLflow CR via `controllerutil.SetControllerReference`, giving Kubernetes GC a safety net when the operator is offline. RoleBinding watches use dedicated per-name caches (`ViewRBWatchCache`, `EditRBWatchCache`) with `metadata.name` field selectors because the operator's RBAC uses `resourceNames`-scoped permissions — a general informer cache without a field selector would be rejected by the API server. The Auth CR watch uses a separate `AuthWatchCache` following the same `GCRBACWatchCache` pattern established for the `mlflow-gc` RBAC objects.

## API Definitions

The `api/` folder contains the API type definitions owned by this repository:

```text
api/
├── mlflowoperator/
│   └── v1alpha1/
│       ├── groupversion_info.go     # MLflowOperator module API registration
│       ├── mlflowoperator_types.go  # MLflowOperator singleton module CR
│       └── zz_generated.deepcopy.go # Auto-generated DeepCopy methods
├── v1/
│   ├── groupversion_info.go     # MLflow API group and version registration
│   ├── mlflow_types.go          # MLflow resource type definitions
│   └── zz_generated.deepcopy.go # Auto-generated DeepCopy methods
```

### Modifying API Types

To add or modify fields in the MLflow resource:

1. Edit the relevant API type file:
   - Add fields to `MLflowSpec` for desired state
   - Add fields to `MLflowStatus` for observed state
   - Use Kubebuilder markers for validation, defaults, and CRD generation

2. Regenerate code and manifests:
   ```bash
   make manifests generate
   ```
   The Makefile intentionally scopes `controller-gen` to the root controller package and the nested `api/` module so nested repo copies or temp trees inside the workspace do not pollute generated output. Keep the Kubernetes dependency versions in the root module and `api/go.mod` aligned so generation runs against the same API types the operator binary uses.

3. The CRDs will be updated at:
   - `config/crd/bases/mlflow.opendatahub.io_mlflows.yaml`
   - `config/crd/bases/components.platform.opendatahub.io_mlflowoperators.yaml`

Changes to the `MLflowConfig` schema must be made in the upstream `mlflow-kubernetes-plugins` repository, then vendored here at `config/crd/mlflow.kubeflow.org_mlflowconfigs.yaml`. This repo references that local copy from `config/crd/kustomization.yaml`.

**Important**: Never manually edit `zz_generated.deepcopy.go` - it's automatically generated by `make generate`.

> Note: json tags are required.  Any new fields you add must have json tags for the fields to be serialized.

## Development

Generated code and manifests are managed through Kubebuilder's code generation tools:

```bash
# Generate CRD manifests, RBAC, and webhooks
make manifests

# Generate Go code (DeepCopy, DeepCopyInto, DeepCopyObject)
make generate
```

**Note**: Always regenerate manifests and code after modifying API types. CI will verify that generated code is up-to-date.

The operator now fails fast at startup when `MLFLOW_IMAGE` is empty. Checked-in manifests still set that environment variable for normal overlay-based installs, and `deploy.py` requires `--mlflow-image` when it is creating an `MLflow` custom resource.
`config/base/networkpolicy.yaml` protects the operator pod: health probes remain reachable on TCP 8081, while metrics TCP 8443 is restricted to the supported platform monitoring namespaces. Keep the explicit `kubernetes.io/metadata.name` namespace selectors aligned with the DSP operator pattern.
During the MLflow modularization transition, keep legacy ODH deployment behavior and the new module-controller path cleanly separated. Prefer isolated helpers for legacy-vs-modular branching, and add concise inline comments only at the toggle boundary or where fallback precedence is otherwise non-obvious.
Keep shipped install manifests under `config/`. CI/local-test-only kustomize trees such as Kind/dev overlays and self-managed PostgreSQL/SeaweedFS scaffolding now live under `.github/test-infra/` so downstream manifest consumers like `opendatahub-operator` only vendor production assets from `config/`. The Kind overlay must re-apply operator image and env replacements from its own `params.env` (`MLFLOW_URL`, `MLFLOW_IMAGE`, `GATEWAY_NAME`, `SECTION_TITLE`) because `config/base` replacements bake those values before the overlay ConfigMap replace; Kind direct artifact-server tests rely on that so `--mlflow-url https://localhost:8444` becomes the generated default artifact root.

When bumping the supported MLflow version, update `config/component_metadata.yaml`, then rerun the version-alignment verification. The Makefile injects `SupportedMLflowVersion` from that metadata via Go `-ldflags`; the test harness and test image read the same value through `scripts/print_supported_mlflow_version.py`. Top-level `scripts/` is preferred for developer-maintenance helpers like this; `test/scripts/` is reserved for test validation helpers.

## Deployment Modes

The MLflow operator supports two deployment modes, configured via the `--mode` flag:

### RHOAI Mode
```bash
--mode=rhoai
```
- Deploys MLflow resources to the `redhat-ods-applications` namespace
- Use the RHOAI overlay: `config/overlays/rhoai/`

### OpenDataHub Mode (default)
```bash
--mode=opendatahub
```
- Deploys MLflow resources to the `opendatahub` namespace
- Use the OpenDataHub overlay: `config/overlays/odh/`

### Deploying with Different Modes

Using kustomize overlays:

```bash
# Deploy with RHOAI mode
kustomize build config/overlays/rhoai | kubectl apply -f -

# Deploy with OpenDataHub mode
kustomize build config/overlays/odh | kubectl apply -f -
```

## Helm Chart

The operator uses Helm charts to manage MLflow resources. The chart is located in `charts/mlflow/` and can be used standalone or via the operator.
Standalone Helm deployments must not orchestrate database migrations; migration orchestration is operator-only.

## Helm Chart and MLflowSpec parity

The Helm chart’s values must maintain parity with the configuration parameters exposed through the MLflowSpec. While the MLflowSpec may introduce additional configuration fields, this should occur only in exceptional and well-justified cases.

As a general principle, configuration options that are specific to OpenDataHub or Red Hat OpenShift AI deployments may remain exclusively within the MLflowSpec and do not need to be represented in the Helm chart values.
Conversely, any configuration that is relevant to users deploying the Helm charts independently of the operator—on generic Kubernetes or OpenShift environments—must be configurable in both the Helm chart values and the MLflowSpec.
### Standalone Deployment

You can deploy MLflow directly using Helm without the operator:

```bash
cd charts/mlflow
helm install mlflow . -n opendatahub --create-namespace
```

### Chart Structure

```
charts/mlflow/
├── Chart.yaml                    # Chart metadata
├── values.yaml                   # Default configuration values
└── templates/                    # Kubernetes manifests
    ├── namespace.yaml
    ├── serviceaccount.yaml
    ├── rbac.yaml
    ├── pvc.yaml
    ├── deployment.yaml           # MLflow server with kubernetes-auth and TLS
    ├── artifacts-deployment.yaml # Optional metadata-aware artifact server
    ├── artifacts-service.yaml    # Optional artifact Service
    ├── cronjob.yaml              # Garbage collection CronJob
    └── service.yaml
```

### OpenShift Integration

When deploying on OpenShift (`openShift.enabled: true`), the deployment includes:

- **In-pod TLS**: Uvicorn terminates TLS using the service-ca-generated secret
- **Service CA**: Automatically provisions TLS certificates
- **FIPS compatibility**: On OpenShift, the operator sets `UVICORN_SSL_CIPHERS=PROFILE=SYSTEM` by default so uvicorn follows the platform crypto policy and continues to accept both TLS 1.2 and TLS 1.3; if the MLflow CR sets `UVICORN_SSL_CIPHERS` in `spec.env`, the operator preserves that value

The Helm chart does not create an OpenShift Route. Create your own Route if you need external exposure on OpenShift.

### Dedicated artifact server

`spec.artifactsServer.enabled` creates an independently scalable `mlflow-artifacts` Deployment and Service; `spec.artifactsServer.replicas` and `spec.artifactsServer.workers` control its pod and per-pod uvicorn worker counts. The operator also creates a `/mlflow-artifacts` `HTTPRoute`, configures the tracking server with `--no-serve-artifacts`, configures both metadata-connected servers with the generated dedicated-route default artifact root, and publishes its complete artifact API root in `status.artifactsUrl`. Because the operator owns that generated root, `spec.defaultArtifactRoot` must be omitted in split mode. That status field is omitted when split serving or its public route is unavailable. The route includes more-specific compatibility matches that rewrite the complete legacy tracking-relative `/mlflow[/suffix]/{api,ajax-api}/2.0/mlflow-artifacts` proxy families to the dedicated prefix, preserving persisted `mlflow-artifacts:/` experiment and run locations, including multipart and presigned operations, when split serving is enabled. It also rewrites the explicit tracking-relative UI artifact handlers for run/model-version downloads, artifact list/upload, trace artifacts, and logged-model artifacts; traffic outside those compatibility rules remains on tracking. The parameterized logged-model endpoints use the narrowest portable Gateway API prefix ending in `/logged-models/`, which necessarily also routes non-artifact logged-model APIs to the metadata-aware artifact Deployment. The tracking Deployment does not mount `spec.storage` in split mode; a file-backed destination is mounted only by the artifact Deployment. As a short-term compatibility topology, the artifact pod runs with `--serve-artifacts`, `--enable-workspaces`, and `--workspace-store-uri=kubernetes://`, receives the same primary/registry/read-replica metadata URI wiring as tracking, and explicitly disables server-side job execution. When metrics are enabled, only the tracking Service carries the `app.kubernetes.io/component: tracking-server` scrape label selected by the `ServiceMonitor`; both Services retain the shared `app` cache label. Operator-managed migrations scale both metadata-connected Deployments to zero and wait for both live replica counts to reach zero before creating the migration Job; disabling split mode during a requested migration defers artifact cleanup until quiescence, migration, and the tracking rollout complete. CA bundle environment settings are rendered through one shared helper for tracking, artifacts, GC, and trace archival, including HTTP/S3 plus PostgreSQL and MySQL clients. Artifact DRA claims are configured independently through `spec.artifactsServer.resourceClaims` and `spec.artifactsServer.resources.claims`; tracking claims are never inherited, while ordinary requests and limits still are. `spec.temporaryStorage.sizeLimit` configures the writable `/tmp` `emptyDir` for both tracking and artifact-server pods. The split mode requires `spec.artifactsDestination`, an explicitly configured external `MLFLOW_URL`, the Gateway API `HTTPRoute` resource, and remote SQL metadata stores. When the `HTTPRoute` API is unavailable, reconciliation fails before cleanup, migration, rendering, or operand mutation so enabling split serving cannot disrupt the current tracking deployment. When split serving is disabled outside migration, cleanup uses the uncached API reader if startup discovery omitted `HTTPRoute` from the cache, ensuring a route from an earlier split deployment is not stranded after a transient discovery failure. Inline SQLite metadata URIs are rejected. CEL cannot inspect Secret-backed metadata URIs, so split-mode reconciliation resolves every configured backend, registry, and read-replica Secret key through the uncached API reader and rejects missing values or non-PostgreSQL/MySQL URIs before cleanup, migration, rendering, or operand mutation. For a `file://` destination, one artifact replica may use `ReadWriteOnce`, while multiple replicas require `ReadWriteMany` as the first access mode. `serveArtifacts` and `artifactsServer.enabled` are mutually exclusive.
The standalone chart defaults `artifactsServer.allowedHosts` to `["*"]` so Gateway Host headers are accepted, matching operator-managed deployments. Production users should replace the wildcard with their external Gateway hostname or hostnames.

### Startup probes

`spec.startupProbe` and the chart's top-level `startupProbe` configure timing for
both tracking and dedicated artifact-server startup checks. Defaults are 18
failures at 10-second intervals (approximately 180 seconds); the HTTPS server-info
endpoint and success threshold remain fixed. Keep these defaults aligned with
the CRD markers. Migration Jobs must continue to clear all three probes.

The tracking server's readiness timeout is exposed as
`spec.readinessProbe.timeoutSeconds` and the chart's `readinessProbe.timeoutSeconds`.
Both default to one second.

### Customizing Values

The MLflow CR spec fields map directly to Helm chart values. See example configurations:
- `config/samples/mlflow_v1_mlflow.yaml` - Local storage (SQLite + file-based artifacts) with a commented DRA example
- `config/samples/mlflow_v1_mlflow_remote_storage.yaml` - PostgreSQL primary/read-replica routing + S3

### Storage Configuration

MLflow has three independent storage components:

1. **Backend Store** (experiment metadata): Inline `backendStoreUri` supports `sqlite://` and `postgresql://`
2. **Registry Store** (model registry metadata): Inline `registryStoreUri` supports the same SQL schemes as `backendStoreUri`
3. **Artifacts Destination** (artifacts storage): Supports `file://`, `s3://`, `gs://`, `wasbs://`, `hdfs://`

The `storage` field in the MLflow CR is **optional** and only needed for file-based storage:

Once `spec.storage` is configured, admission prevents removing it or changing its access modes because the operator retains the existing PVC and Kubernetes access modes are immutable. Legacy resources with omitted access modes may normalize them once to `ReadWriteOnce`.
Multiple tracking replicas require `ReadWriteMany` when tracking uses persistent storage for SQLite, secret-backed metadata with an unknown scheme, or locally served artifacts; an otherwise unused configured PVC does not impose that restriction.
Enabling trace archival on an existing `ReadWriteOnce` deployment that shares PVC-backed metadata or uses a local archive requires preserving the data and recreating the MLflow resource and PVC with `ReadWriteMany`; access modes cannot be widened in place.

**When to configure storage:**
- Using `sqlite://` for backend/registry store
- Using `file://` for artifacts destination
- Development/testing with local storage

**When storage is NOT needed:**
- Using remote database (PostgreSQL, MySQL)
- Using remote object storage (S3, GCS, Azure Blob)
- Production deployments (recommended)

**Examples:**

Local storage (requires PVC):
```yaml
spec:
  storage:
    accessModes:
      - ReadWriteOnce
    resources:
      requests:
        storage: 10Gi
  backendStoreUri: "sqlite:////mlflow/mlflow.db"
  registryStoreUri: "sqlite:////mlflow/mlflow.db"
  artifactsDestination: "file:///mlflow/artifacts"
  serveArtifacts: true
```

Remote storage (no PVC):
```yaml
spec:
  # No storage field needed
  backendStoreUri: "postgresql://user:pass@host:5432/mlflow"
  artifactsDestination: "s3://my-bucket/artifacts"
  defaultArtifactRoot: "s3://my-bucket/artifacts/runs"
  serveArtifacts: true
  envFrom:
    - secretRef:
        name: aws-credentials
```

Optional read-replica routing is configured with exactly one of `readReplicaBackendStoreUri` or `readReplicaBackendStoreUriFrom`. The replica must already have a compatible schema. One replica URI is used for both tracking and model-registry reads, so deployments with separate tracking and registry databases should configure it only when that endpoint can correctly serve both stores.

PVC mounts are workload-specific. GC mounts configured storage only for local or Secret-backed backend metadata, not inline PostgreSQL with proxied remote artifacts. Its `MLFLOW_TRACKING_URI` includes the active server's static prefix and targets the dedicated artifact Service in split mode so persisted `mlflow-artifacts:/` locations remain deletable. Trace archival mounts configured storage for local archive output or metadata that may be local. A Secret-backed metadata URI with no `spec.storage` is treated as remote and must not make trace-archival rendering require or mount a PVC; when storage is configured, the unknown Secret scheme is conservatively treated as potentially local.

### Operator-managed database migration

- `spec.migration.mode` controls operator-managed migration behavior:
  - `Automatic` (default) runs the migration Job on bootstrap and whenever `status.version` differs from the operator-supported MLflow version
  - `Always` reruns the migration flow for each new desired generation, meaning each new revision of the MLflow resource after its desired state changes, before the MLflow Deployment is scaled back up
- `spec.migration.ttlSecondsAfterFinished` optionally overrides how long finished operator-managed migration Jobs are retained before Kubernetes TTL cleanup may remove them; when omitted, the operator defaults to 86400 seconds (24 hours), and values below 3600 seconds (1 hour) are rejected
- Finished migration Jobs can therefore remain visible for up to 24 hours in shared namespaces such as `redhat-ods-applications`, which is intentional so admins have time to inspect logs after upgrades
- `status.version` records the last supported MLflow version that successfully completed the operator-managed migration/deploy flow
- The `Migration` status condition records the per-generation migration state via `observedGeneration`: `Unknown` while migration is in progress or retrying after a transient failure, `True` after success, and `False` after a terminal failure
- Operator-managed migration only supports documented SQL metadata store URIs (`sqlite://`, `postgresql://`) for backend and registry stores; inline `file://` metadata URIs are intentionally rejected and are not supported for operator-managed migration
- If `spec.image.image` overrides the default image, the operator still uses that image for the migration Job to support hotfix and test images, but it does not prevalidate the custom image's migration runtime contract before scale-down; an incompatible custom image can therefore fail after the MLflow Deployment has been scaled down and cause downtime
- The operator-managed migration Job verifies that the resolved MLflow image reports `SupportedMLflowVersion` before it advances `status.version`
- Kubernetes Job retries remain finite, but the operator recreates fresh migration Jobs after a short delay for retryable failures such as transient connectivity problems; terminal failures such as version mismatches, unsupported metadata store URIs, or known Alembic revision-resolution errors stop automatic retries
- For ODH/RHOAI MLflow images that ship `mlflow.store.db.migration_gap`, the operator-managed migration Job runs the backend-only RHOAI `3.3 -> 3.4` gap repair before the generic MLflow migration logic; this replaced the earlier Deployment init-container approach
- The presence-based `mlflow.opendatahub.io/force-migrate` annotation forces a one-shot migration; the operator clears it after a successful forced run, and if a finished Job already exists for the current desired generation, the operator deletes it first so it can create the replacement Job with the same generated name. Terminal migration failures instruct admins to use that annotation after fixing the issue.
- When backend and registry store URIs differ, the migration Job must handle them independently and only advance `status.version` after both succeed
- Migration Jobs must explicitly neutralize `MLFLOW_READ_REPLICA_BACKEND_STORE_URI`; schema initialization and upgrades always target the primary backend and registry stores
- The admin-run trace analytics prepopulation Job must not overlap database migrations and never advances the Alembic revision; the final operator-managed upgrade remains required. See `docs/trace-analytics-prepopulation.md`.

## Testing

### Unit Tests

Unit tests are located in `internal/controller/` and can be run with:

```bash
make test
```

### E2E Tests

End-to-end tests are located in `test/e2e/` and require a Kind cluster:

```bash
make test-e2e-full
```

`make test-e2e` expects an already-running Kubernetes cluster and does not create one.
`make test-e2e-full` creates a Kind cluster (`KIND_CLUSTER`, default `mlflow`), builds/loads the image, and runs e2e tests.
`make test-e2e-upgrade` runs the upgrade-focused e2e suite against an existing cluster and expects `MLFLOW_SEED_IMAGE` to point at a known-good MLflow `3.10.1` seed image plus `MLFLOW_RUNTIME_IMAGE` to point at the current target MLflow image. The seed default is pinned to the ODH release 1.1 digest (`v3.10.1+rhaiv.3`) so the upgrade path does not depend on rebuilding an intermediate seed image during test setup. The GitHub workflow deploys a `3.10.1`-compatible operator image plus a running MLflow `3.10.1` instance, and the upgrade Ginkgo test then scales the operator down, repins the MLflow CR to the current runtime image, switches the operator Deployment to the current image, and scales the operator back up before verifying the operator-managed migration flow.
Kind `test/e2e` has no DSC. `e2e_test.go` covers the `MLflowOperator` handoff in a nested Ordered context: operand Deployment/Service(/HTTPRoute) health, in-cluster Service reachability via `server-info` (HTTPRoute stays object-exists because Kind has no Gateway controller), `MLflow` spec reconcile into the managed Deployment (via `spec.resources` patch and rollback; replica scale-up is not tested on sqlite/RWO Kind because of #190 CEL), `MLflowOperator.status.observedGeneration` after a `spec.gateway.domain` patch, `status.releases` plus the `odh-mlflowoperator-config` platform handshake (including a `platformVersion` bump and restore), and operand GC after `MLflow` deletion. `upgrade_e2e_test.go` asserts `MLflowOperator.status.releases` after a successful 3.10.1 → current migration once the module-controller path is enabled, then deletes MLflow before MLflowOperator so the protection finalizer can release. DSC `Removed` and full platform upgrade/downgrade stay in ODH e2e.
Cluster cleanup is a separate step:

```bash
make cleanup-kind-cluster
```

Quick workflow:

```bash
# Full e2e run against Kind
make test-e2e-full

# Upgrade-focused e2e run against an existing cluster
make test-e2e-upgrade \
  MLFLOW_SEED_IMAGE=quay.io/opendatahub/mlflow@sha256:ad51bbd7f770491da88dc1db3b3c84f7471d25c48026ecb385180b63b18f4c64 \
  MLFLOW_RUNTIME_IMAGE=localhost/mlflow-runtime:ci

# Cleanup when done
make cleanup-kind-cluster
```

Trace archival e2e is split across layers. Ginkgo in `test/e2e/` covers CEL rejection plus operator resource lifecycle and disable-path cleanup; it uses a non-firing CronJob schedule (`0 0 29 2 *`) and dummy postgres/S3 URIs, and it does not start a live archival Job. Disable-path cleanup waits for the CronJob, ConfigMap, and ServiceAccount to disappear, then also waits until ClusterRoleBinding `mlflow` no longer includes `mlflow-trace-archival-sa` and the Deployment no longer references the archival ConfigMap (env, volume, and volumeMount). Live Jobs against `file://` are avoided because the default PVC is ReadWriteOnce and cannot be mounted by a CronJob while the server is running. The test deployer also omits trace archival whenever either metadata store is SQLite because its Kind PVC is `ReadWriteOnce`; those S3 rows test tracking and artifact behavior without the archival CronJob. For S3-compatible storage with PostgreSQL backend and registry stores, `mlflow-tests` smoke coverage creates several traces, waits past a short harness retention (`TRACE_ARCHIVAL_RETENTION`, default `1m` in `test-run.sh`), runs a Job from the CronJob `jobTemplate`, then checks that archive objects appeared, traces remain readable, and `SPANS_LOCATION=ARCHIVE_REPO`. Direct S3 archive checks read `MLFLOW_S3_ENDPOINT_URL`; `test-run.sh` exports that from the SeaweedFS port-forward for `s3` and from the resolved `S3_ENDPOINT_URL`/`AWS_DEFAULT_ENDPOINT` for `externals3`. That live Job smoke is `TestTraceArchival` in `mlflow-tests/tests/test_trace_archival.py` and uses the shared `TestBase` actions/validations step style. Operator deployments serve REST under `--static-prefix=/mlflow`, but the runtime mounts OTLP span ingest at unprefixed `/v1/traces`. OpenShift HTTPRoute rewrites `/mlflow/v1` to `/v1`; Kind port-forward does not. The smoke test posts the OTLP payload to both the prefixed tracking URI and the unprefixed origin so the archival scheduler sees `SPANS_LOCATION=TRACKING_STORE`.
SQL trace rollup smoke coverage lives in `TestTraceRollups` (`mlflow-tests/tests/test_trace_rollups.py`). The harness enables it for S3-compatible suites that deploy both MLflow and PostgreSQL and skips reused deployments/infrastructure and explicit external PostgreSQL hosts. Eligible deployments set a non-firing CronJob schedule (`0 0 29 2 *`, `Etc/UTC`). A missing CronJob fails the test. The test verifies the CronJob schedule, timezone, and backend Secret wiring, then creates two distinct one-off Jobs from its `jobTemplate`. It seeds five traces across two complete historical UTC days before the first pass and two more on the earlier day before the second pass. Each pass checks each day’s materialized rows, the public metrics across both days, and source trace metadata. A temporary change to the materialized count and maximum latency for each day proves the public API reads both summaries. The test restores each day’s values immediately. Teardown deletes the test Jobs before deleting the experiment's rollup rows. The CronJob owns the one-off Jobs for cascading cleanup if pytest exits early.

Garbage-collection e2e follows the same split. Ginkgo verifies `spec.garbageCollection` creates and, when removed, cleans up `mlflow-gc`, `mlflow-gc-sa`, and the suffixed GC ClusterRole/ClusterRoleBinding; that role must grant `list` on cluster-scoped `namespaces` because `mlflow gc --all-workspaces` resolves the Kubernetes workspace provider. It uses the same non-firing schedule. For S3-compatible rows with PostgreSQL backend and registry stores, the harness enables GC and `TestGarbageCollection` soft-deletes an experiment containing a run artifact, starts a one-off Job from the `mlflow-gc` CronJob template, and verifies that the run, experiment, and backing S3 object are permanently removed. This test is also selected in the split artifact-server S3 matrix, where it covers artifact-server locations. Do not enable the live GC smoke test for `file://` rows with the default ReadWriteOnce PVC.

For self-deployed SeaweedFS TLS runs, `mlflow-tests/images/test-run.sh` extracts all `.crt` and `.pem` entries from the configured CA ConfigMap and exports them through the standard Python, requests, curl, and AWS CA environment variables. Preserve that trust setup for presigned artifact downloads; do not replace it with disabled certificate verification.

### MLflow upgrade pytest phases

The `mlflow-tests/` suite also contains opt-in, version-gated upgrade pytest coverage under:

- `mlflow-tests/tests/upgrade/pre_upgrade/`
- `mlflow-tests/tests/upgrade/post_upgrade/`

Versioned files are named by the minimum supported MLflow major/minor version they apply to. For example, `test_3_10.py` runs only when the relevant pre-upgrade version is at least `3.10`. Ignore build suffixes such as `+rhaiv.3`; always normalize to `x.y`.

Selection rules:

- `pre_upgrade` files compare their filename threshold against `MLFLOW_TEST_SUPPORTED_VERSION`
- `post_upgrade` files compare their filename threshold against the pre-upgrade version stored in the namespace-scoped ConfigMap `mlflow-upgrade-test-version`
- The ConfigMap lives in the same static upgrade workspace namespace used by the seeded MLflow resources so pre/post phases share one namespace-scoped handoff point
- A missing post-upgrade handoff ConfigMap is treated as "no matching versioned dataset for this source version" and should exit cleanly as a successful skip; malformed or empty ConfigMap contents must still fail the run instead of being treated as an empty selection
- Harness-driven upgrade phases use the static `upgrade_test_workspace` namespace as the source of truth for both pytest setup and shell-harness RBAC/workspace creation
- Seeded `pre_upgrade` runs against source MLflow versions before `3.12` must use tracking URIs without the `/mlflow` static prefix; `post_upgrade` and current-version runs still use the prefixed `/mlflow` API path
- When `INFRASTRUCTURE_PLATFORM` is unset, `mlflow-tests/images/test-run.sh` must treat OpenShift as present only if `kubectl api-resources --api-group=route.openshift.io -o name` returns at least one resource; checking the command exit code alone misdetects Kind as OpenShift and breaks the upstream `postgres:13` overlay selection
- On OpenShift, `mlflow-tests/images/test-run.sh` now uses the MLflow CR `status.url` gateway address by default, but `FORCE_PORT_FORWARD=true` forces the legacy localhost port-forward path when a run must bypass gateway routing
- The chart-managed MLflow pod keeps its liveness probe on `/health` but uses `/api/3.0/mlflow/server-info` for readiness because the Kubernetes auth plugin leaves that route unauthenticated while exercising a more representative API path
- `mlflow-tests/images/test-run.sh` now uses `kubectl wait --for=condition=Available --timeout=300s` on the MLflow CR and then polls the resolved `MLFLOW_TRACKING_URI` `/api/3.0/mlflow/server-info` endpoint for up to 3 minutes, and it runs `mlflow-tests/images/collect-debug-logs.sh` if pre-pytest readiness checks such as `status.url`, `Available`, `server-info`, or post-upgrade `status.version` time out
- Pre-pytest harness failures (config validation, CSV patch, `deploy.py`, workspace namespace creation, RBAC, `status.url`, Available, server-info, post-upgrade `status.version`, kube token) must write a failing JUnit XML into `TEST_RESULTS_DIR` as `xunit_report_${STORAGE_TYPE}.xml` (or `xunit_report.xml` when `STORAGE_TYPE` is unset) with suite name from `-o junit_suite_name=…` (default `mlflow-e2e`). Do not overwrite an existing pytest report. Jenkins already archives `*unit*.xml` from `/mlflow/results`; without this file the abort is invisible in Test Result / Report Portal e2e
- Keep probe files, failure snapshots, and full debug logs in `TEST_RESULTS_DIR/debug/<storage>/` so sequential backends cannot reuse earlier diagnostics. Use `debug/bootstrap/` before a storage type is set; keep JUnit XML files at the results root for Jenkins collection.
- Preserve spaces in quoted pytest suite-name overrides. Server-info readiness requires curl exit zero and HTTP 200. Sanitize all harness JUnit text and attributes to XML 1.0 characters, including when refreshing diagnostics after byte-truncated UTF-8 snapshots.
- On those same harness aborts, write a compact `TEST_RESULTS_DIR/debug/<storage>/failure-snapshot.txt` (deployments, pods, MLflow CR conditions, warning events, last server-info HTTP/body) into the JUnit error body and console. Keep full pod logs in `collect-debug-logs.sh` artifacts. `deploy.py` failures must also run `collect-debug-logs.sh`. Server-info retries must log HTTP status, curl stderr, and a body preview on every attempt instead of only "retrying in 5s"
- Upgrade experiment seeding retries setup failures with a short backoff and reuses the named experiment when `create_experiment` reports that it already exists
- Normal current-version multi-backend `mlflow-tests/images/test-run.sh` runs must tear down the `MLflow` CR plus any self-managed PostgreSQL / SeaweedFS infrastructure between backend suites so the next suite does not inherit metadata or object-storage state from the prior one. The same cluster-scoped `MLflow` CR must also be deleted after the last suite, including pytest failures, and `test-run.sh` must trap `INT`/`TERM` as well as `EXIT`. A leftover instance keeps `MLflowOperator` from reaching Removed (`MLflowInstancesPresent` / `mlflow.opendatahub.io/mlflow-operator-protection`). Do not rely on Jenkins stage teardown to delete it.
- Preserve the upgrade tracking-URI prefix logic on every connectivity path: seeded source versions before `3.12` still need a prefixless tracking URI even on the OpenShift `status.url` branch
- Harness-driven upgrade phases require exactly one artifact backend; do not rely on the default multi-backend `file,s3` loop for `-m pre_upgrade` or `-m post_upgrade`
- Launch host-networked upgrade test containers through `mlflow-tests/images/run-integration-tests.sh`; it maps `minio-service.<namespace>.svc.cluster.local` to the harness port-forward for SeaweedFS presigned URLs and is the shared source of container launch behavior
- Harness-driven preserve/reuse flows also require exactly one artifact backend when `SKIP_CLEANUP=true`; reject ambiguous multi-backend preserve requests instead of preserving only the last backend
- With `SKIP_DEPLOYMENT=true`, resolve `spec.artifactsServer.enabled` and `spec.serveArtifacts` from the reused MLflow CR before artifact validation, readiness, URI setup, and pytest exports. Omitted CR booleans default to false; read failures must emit harness JUnit errors. Do not overwrite reused settings with deployment flags or validate unused metadata deployment flags. `ARTIFACTS_SERVER_GATEWAY` is a requested validation mode, effective only when the CR enables the artifact server. Fresh deployments remain flag-driven.
- Harness-driven `SKIP_DEPLOYMENT=true` reuse runs preserve the reused `MLflow` CR and RBAC by default; set `CLEANUP_REUSED_RESOURCES=true` to always tear them down after validation, or `CLEANUP_REUSED_RESOURCES=on_success` to preserve failed runs for debugging while still cleaning up successful runs when `SKIP_CLEANUP=false`
- Local Fedora/SELinux validation of the containerized `mlflow-tests` harness can fail before pytest starts if the test image (runs as UID `1001`) cannot read `~/.kube/config` or write the mounted results directory. Treat these as host-environment blockers, not suite failures: when reproducing the workflow locally, prefer running the container as the host user (for example `--user "$(id -u):$(id -g)"`) and keep SELinux-friendly bind labels such as `:z` on shared mounts or `:Z` on private writable temp/result directories.
- Dedicated artifact-server smoke coverage is split by backend and capability. The operator GitHub Kind workflow installs the pinned `HTTPRoute` CRD before operator startup, provides `mlflow-artifacts-tls`, and runs independent PostgreSQL/PostgreSQL/file and PostgreSQL/PostgreSQL/S3 rows. Both port-forward the artifact Service to test workspace-authenticated upload, list, and download directly; multipart create/abort runs only for S3-compatible storage. Downstream OpenShift additionally sets `ARTIFACTS_SERVER_GATEWAY=true` to wait for route acceptance and verify tracking-relative rewrites from artifact pod access logs. All tests carry the `smoke` and `artifacts_server` markers; Kind skips only the Gateway-specific tests.

The PostgreSQL upgrade from MLflow 3.14.0 to 3.17.0 verifies that trace rollups work under the default operator settings. Upgrades from MLflow 3.17 or newer verify that existing rollup rows survive migration.
See the [OpenShift trace rollup upgrade instructions](mlflow-tests/images/README.md#trace-rollup-upgrade-on-openshift). Standalone maintenance also requires `OPENSHIFT_TRACE_ROLLUP_UPGRADE=true`, MLflow 3.17+, and harness-managed PostgreSQL on OpenShift.

These upgrade pytest suites are opt-in only. A plain `pytest -v` run should not execute them unless the pytest marker expression explicitly selects `pre_upgrade` or `post_upgrade`.

The long-form testing map for the RHOAI MLflow fork now lives in
`docs/rhoai-mlflow-testing.md`. Keep that guide aligned whenever Jenkins
shift-left MLflow entrypoints, workflow names in this repository, or the MLflow
fork's migration-gap and UI-E2E references change.

### Trace analytics prepopulation phase

See `docs/rhoai-mlflow-testing.md` for setup and coverage limits.

- Require explicit `trace_analytics_prepopulation` marker selection and an eligible self-deployed PostgreSQL suite with `TRACE_PREPOPULATION_IMAGE`.
- Pass `TRACE_PREPOPULATION_SOURCE_REVISION` from the selected source operand. The RHOAI Kind run expects MLflow 3.14.0 at `a8b9c0d1e2f3`; it is not an OpenShift/OLM release validation. Enable the weekly run only after a manual run establishes a passing digest pair.
- Keep decoded database credentials out of shared state and raw Job logs out of reports/debug artifacts. Read Secrets/logs without preloading to avoid Kubernetes DEBUG body logging.

### Linting

This repo uses golangci-lint; to ensure linting is successful after code changes, run

```bash
golangci-lint run
```

### README.md

Whenever making any changes, always ensure the content in the README.md at the root of the repo is up to date.

### Sample CRs (config/samples/)

The `config/samples/` directory contains example MLflow custom resource configurations that demonstrate different deployment scenarios. These samples serve as:
- Reference documentation for users
- Test cases for validation
- Examples in the README

**Available samples:**

1. **mlflow_v1_mlflow.yaml** - Default configuration
   - OpenShift deployment with service-ca certificates
   - Local storage (SQLite + file-based artifacts)
   - TLS terminated by MLflow (uvicorn) using service-ca certs
   - Includes a commented `spec.resourceClaims` plus `spec.resources.claims` Dynamic Resource Allocation example

2. **mlflow_v1_mlflow_minimal.yaml** - Minimal configuration
   - Local storage with minimal resources
   - Suitable for development/testing

3. **mlflow_v1_mlflow_manual_tls.yaml** - Manual TLS configuration
   - Vanilla Kubernetes deployment
   - Manual TLS certificate management
   - Shows upstreamCASecret configuration

4. **mlflow_v1_mlflow_remote_storage.yaml** - Remote storage with garbage collection
   - PostgreSQL primary/read-replica routing for metadata
   - Configurable startup probe for slow external-database initialization
   - Commented readiness timeout override for the tracking server
   - S3 for artifacts
   - No PVC required (fully remote)
   - Multi-replica deployment
   - `temporaryStorage.sizeLimit` override for proxied artifact serving
   - Periodic garbage collection via CronJob
   - `mlflow-gc-sa` ServiceAccount for the CronJob
   - Suffixed `mlflow-gc{{ resourceSuffix }}` ClusterRole and ClusterRoleBinding for the CronJob
   - Commented `serviceAccountAnnotations` example for AWS IRSA / workload identity

5. **mlflow_v1_mlflow_digest.yaml** - Digest-based images
   - Uses SHA256 image digests for reproducibility
   - Shows MLflow image by digest
   - Includes instructions for obtaining digests

6. **mlflow_v1_mlflow_trace_archival.yaml** - Trace archival configuration
   - PostgreSQL for metadata, S3 for artifacts and trace archive
   - CronJob runs the standalone trace archival module on a schedule
   - Archival config mounted into the MLflow server for UI awareness
   - Configures archival location, retention, schedule, and max traces per pass
   - Local `file://` archival requires storage whose first access mode is `ReadWriteMany`

7. **mlflow_v1_mlflow_artifacts_server.yaml** - Dedicated artifact server
   - Separate tracking and metadata-aware artifact-serving Deployments
   - Independent artifact-server replicas and resources
   - Commented workload-specific Dynamic Resource Allocation claims
   - PostgreSQL metadata plus shared S3 artifact storage
   - Requires the external MLflow gateway URL and Gateway API `HTTPRoute`

8. **mlflow_v1_mlflowconfig.yaml** - Namespace artifact storage override
   - Override artifact storage with custom bucket and path
   - Example of namespace-specific artifact configuration
   - Requires Secret with S3 credentials in the same namespace

9. **mlflow_v1_mlflow_trace_rollups.yaml** - SQL trace rollup maintenance

10. **trace_analytics_prepopulation_job.yaml** - Trace analytics prepopulation Job (non-CR)
    - Standalone, manually applied Job for live deployments with a Secret-backed primary PostgreSQL backend
    - Does not advance the Alembic revision; see `docs/trace-analytics-prepopulation.md`

**When to update samples:**

Samples MUST be updated when:
- API fields are added, removed, or renamed in `api/v1/mlflow_types.go`
- The upstream `MLflowConfig` CRD changes in a way that affects `config/samples/mlflow_v1_mlflowconfig.yaml`
- Default values change in the controller or Helm chart
- New configuration features are added
- Configuration semantics change

**How to validate samples:**

After updating samples, ensure:
1. All samples are valid against the CRD:
   ```bash
   make manifests  # Generate CRDs first

   # Validate locally (client-side only, no cluster required)
   # Find all MLflow sample files by parsed kind, not string matching
   mapfile -t MLFLOW_SAMPLES < <(
     python3 test/scripts/classify_samples.py config/samples \
       | awk -F'\t' '$1=="MLflow"{print $3}' | sort -u
   )
   for sample in "${MLFLOW_SAMPLES[@]}"; do
     echo "Validating $sample..."
     cat config/crd/bases/mlflow.opendatahub.io_mlflows.yaml "$sample" | \
       kubectl apply --dry-run=client -f -
   done

   # Validate MLflowConfig samples
   # Note: Validate these against a cluster after installing the vendored CRD:
   #   kubectl apply -f config/crd/mlflow.kubeflow.org_mlflowconfigs.yaml
   mapfile -t MLFLOWCONFIG_SAMPLES < <(
     python3 test/scripts/classify_samples.py config/samples \
       | awk -F'\t' '$1=="MLflowConfig"{print $3}' | sort -u
   )
   for sample in "${MLFLOWCONFIG_SAMPLES[@]}"; do
     echo "Validating $sample..."
     kubectl apply --dry-run=server -f "$sample"
   done

   # CI automatically validates samples on every PR with full schema validation
   # (CI installs CRDs into a Kind cluster before validation)
   ```

2. Helm chart can render all configurations:
   ```bash
   # Test each sample's configuration maps to valid Helm values
   make test
   ```

3. Examples in README.md reference the correct sample files

> **Note**: `kubectl apply --dry-run=client` performs client-side validation only and does NOT connect to any cluster or deploy anything. It's safe to use for local development.

**Automated validation:**

The `.github/workflows/validate-samples.yaml` workflow automatically validates samples on every PR:
- Creates a Kind cluster for validation
- Installs the CRD into the cluster
- Validates all samples against the CRD schema using `kubectl apply --dry-run=server` (full server-side validation)
- Verifies samples are documented in AGENTS.md
- Verifies samples are referenced in kustomization.yaml
- Runs on changes to samples, API, or CRD definitions

**Sample maintenance checklist:**
- [ ] All samples use current API version and fields
- [ ] Comments accurately describe what each field does
- [ ] Deprecated fields are removed or marked as deprecated
- [ ] New features have at least one example in samples
- [ ] kustomization.yaml lists all available samples
- [ ] Each sample has a clear use case and description

## CI/CD Workflows

The repository uses GitHub Actions for continuous integration. Key workflows:

### `.github/workflows/validate-samples.yaml`
Validates sample CRs on every PR:
- **Purpose**: Ensures samples remain valid as API evolves
- **Validations**:
  - CRD schema compliance using kubeconform
  - All samples documented in AGENTS.md
  - All samples referenced in kustomization.yaml
- **Triggers**: Changes to samples, API, CRD, or workflows
- **Prevents**: Merging invalid or undocumented samples

### Other Workflows
- `pr-build-validation.yml` - Runs only in `opendatahub-io/mlflow-operator`. Resolves both required ODH Konflux PR targets from `.tekton`, validates packaging, source revision, base-branch coverage for both targets and hermetic inputs, verifies the published image attestations, builds and smoke-tests available images, then runs the `MLflowOperator`/`MLflow` Kind handoff through the repository-variable `MLFLOW_IMAGE`. Keep Dockerfile and context assertions sourced from `.tekton`; only documentation-only changes or base branches that the trusted base-branch policy does not build may skip, and unknown paths must run. On a covered branch, a candidate that removes required PipelineRun coverage must fail rather than skip. If the base lacks the trusted skip policy, run validation. Keep the summary verdict inline and independent of checkout scripts. Do not make the summary required until OpenShift service-CA/TLS evidence has been recorded.
- `openshift-validation.yml` - Manual, protected-environment evidence run in `opendatahub-io/mlflow-operator` that deploys the candidate operator, the candidate source commit's selected production overlay under `config/overlays`, and digest-pinned MLflow image from `TRUSTED_REGISTRY` to a disposable OpenShift cluster; it requires and records the ODH Konflux tests digest. It records service-ca certificate, ServiceMonitor, image-digest and cluster-version evidence. Run it before enabling the PR build summary as the module merge gate; it is not a substitute for the fast Kind job.
- `verify-codegen.yml` - Validates generated code is up-to-date
- `test.yml` - Runs unit tests
- `lint.yml` - Runs golangci-lint
- `build-and-push-test-image.yml` - Publishes the public `quay.io/opendatahub/mlflow-tests` image for `main`, `release-*`, and `rhoai-*` branches as a multi-arch manifest covering `amd64` and `arm64`; keep `mlflow-tests/images/Dockerfile.konflux` downloads architecture-aware (`TARGETARCH`) whenever adding new CLI tooling
- `integration-tests.yml` - Normal MLflow runtime workflow for push and pull request validation. It builds one operator image artifact from this repository, one MLflow runtime image artifact from the matching owner MLflow repository, and one `mlflow-tests` image artifact from this repository, then reuses those artifacts in the current-version integration matrix by executing the test image as the harness entrypoint. The one intentional exception is ODH default-branch parity: operator `main` maps to `opendatahub-io/mlflow@master`. The operator image build uses `Dockerfile.konflux` when that file exists in the checked-out branch and falls back to `Dockerfile` otherwise. Built-image version alignment remains RHDS-only, and ODH push/PR activity targeting `main` still verifies the default image version from the checked-out repo without depending on the runtime-image build job. The workflow also carries a Jenkins-like multi-backend matrix row that runs `file,s3` in a single `test-run.sh` invocation so between-suite teardown regressions are exercised in CI. It adds independent file and S3 direct artifact-server smoke rows while loading the shared matrix, rather than storing those rows in `integration-matrix.json`, until the companion MLflow workflow forwards the artifact-server mode.
- `upgrade-validation.yml` - Upgrade-focused MLflow workflow for push and pull request validation. It builds and reuses the same operator, runtime, and test image artifacts for two complementary marker-validation jobs plus the upgrade-path e2e job. `current-upgrade-pytest-validation` runs `mlflow-tests` `pre_upgrade` / `post_upgrade` directly on the PR-built images so the upgrade-tagged pytest machinery itself and additive datasets such as `3.11` stay exercised. `seeded-upgrade-state-validation` now seeds a fully source-compatible `3.10.1` deployment by pairing the pinned ODH release 1.1 MLflow runtime digest with the matching pinned `quay.io/opendatahub/mlflow-operator` digest, restoring the operator `config/rbac` tree from commit `38b88c61fa4acd0f35081e4d0685c10c0c5bea91` before the pre-upgrade deployment, then reapplying the current operator manifests as part of the upgrade to the PR-built operator before it runs the `mlflow-tests` `post_upgrade` suite against that upgraded state across both file and S3 artifact backends. The live `upgrade-tests` e2e job follows the same source-compatible seeding model and reapplies the current operator manifests after seeding so the later image-only upgrade step in the test runs with current RBAC. The `build-mlflow-tests-image` job also verifies that the direct-execution test image exposes the repo's normalized supported MLflow version through `MLFLOW_TEST_SUPPORTED_VERSION`, matching the Jenkins-style container entry path. The workflow still retags the pinned MLflow seed runtime digest to a local tag before `kind load`, but it now references the pinned seed operator digest directly from Quay. Failed jobs upload debug artifacts with namespace snapshots plus operator, MLflow, and migration-job pod logs and descriptions when available.
- `operator-chaos.yml` - Offline operator-chaos upgrade-risk gate. It validates `chaos/knowledge/mlflow.yaml`, runs `operator-chaos preflight --local`, diffs the base and PR knowledge models with `operator-chaos diff --breaking`, compares the checked-in MLflow CRD schema with `operator-chaos diff-crds`, previews generated upgrade experiments with `operator-chaos simulate-upgrade --dry-run`, and fails fast when validation, command execution, or breaking knowledge/CRD changes are reported. This workflow is intentionally asset-focused and does not create a cluster or execute live chaos experiments.
- `verify-mlflow-version-alignment.yml` - Scheduled ODH-only default-image alignment check. It runs directly from the checked-out operator repo and verifies the `config/base/params.env` plus `.github/test-infra/overlays/kind/params.env` defaults against the supported MLflow version metadata without instantiating the heavier integration workflow.
- `trace-analytics-prepopulation.yml` - On-demand and opt-in weekly Kind component test. Pins the RHOAI 3.5.4 MLflow source operand and verifies prepopulation and upgrade with a separately selected RHOAI 3.6 candidate.
- `test-e2e.yml` - Runs end-to-end tests
- `verify-kustomize.yml` - Validates kustomize overlays
- `kube-linter.yml` - Tier 1 static manifest validation as a per-profile CI matrix (`make lint-manifests/<profile>`): the registry `hack/lint-manifests.mk` defines one target per deployment context — the operator kustomize roots (base, odh, rhoai) rendered with the pinned Kustomize and the `charts/mlflow` operand chart rendered with pinned Helm 4 using the value sets from `test/scripts/verify-manifests.sh` — and each target calls the generic single-profile engine `hack/lint-manifests.sh` (render streams straight into pinned kube-linter per `.kube-linter.yaml`; check exclusions carry inline evidence and a one-line re-arm path). The CI matrix is discovered from the registry (`make print-lint-profiles`), so adding a profile needs no workflow change. Selected-check findings fail CI (per-profile advisory is possible via a target-specific `KUBE_LINTER_FAIL_ON_FINDINGS = false`), and each profile's SARIF report uploads to Code Scanning under its own category

**When modifying workflows:**
- Follow existing patterns and naming conventions
- Always pin external GitHub Actions or reusable workflow references to immutable commit SHAs rather than floating tags or branches; resolve the current SHA programmatically when updating them
- Update AGENTS.md if adding new validation requirements
- Test workflow changes in a fork before merging

## Agent notes

Any agent working with this repo should always ensure:
1. **AGENTS.md** is kept up to date with any changes made to this repo. Only add changes that will help future agents, take care not to add unnecessary noise.
2. **config/samples/** directory contains up-to-date example CRs that reflect the current API structure
3. **README.md** references are consistent with actual sample files
4. **GitHub workflows** will automatically validate samples—ensure changes pass CI checks
5. **Code Comments** do not make self-evident code comments, especially when the information is plainly obvious looking at the code
6. **`chaos/knowledge/mlflow.yaml`** stays aligned with the stable RHOAI operator and default MLflow steady-state topology; update it whenever controller-managed resources, the checked-in MLflow CRD, or the default chart/RBAC shape changes in ways the operator-chaos workflow should model
