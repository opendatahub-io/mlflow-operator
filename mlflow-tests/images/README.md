# MLflow Operator Integration Tests

This directory contains the integration test image and orchestration script for the MLflow Operator.
Tests are intended to be run against a live OpenShift cluster with the MLflow Operator already installed
(via RHOAI or ODH). They are also used in CI via the test container image defined in `Dockerfile.konflux`.

The tests validate workspace-scoped RBAC behaviour by deploying a real MLflow instance via the operator,
then exercising experiment, model, and artifact operations as users with varying Kubernetes permissions.

## Prerequisites

- Logged into an OpenShift cluster (`oc whoami` should succeed)
- The MLflow Operator is already deployed (via RHOAI or ODH)
- `uv` is installed (for local runs outside the container)
- `oc` CLI is installed and on `PATH`

## Running tests locally (out-of-cluster)

On generic Kubernetes, the harness port-forwards the MLflow service to `localhost:8443` so the test
client can reach it from your machine. On OpenShift, it instead uses the MLflow CR `status.url`
gateway address by default. Set `FORCE_PORT_FORWARD=true` if you need the old localhost path on
OpenShift as well.

```bash
cd mlflow-tests

# Full run: deploys MLflow, runs tests, cleans up
bash images/test-run.sh

# Use a custom MLflow server image (recommended when testing against a specific commit)
MLFLOW_IMAGE=quay.io/opendatahub/mlflow:master bash images/test-run.sh

# Force localhost port-forwarding even on OpenShift
FORCE_PORT_FORWARD=true bash images/test-run.sh

# Skip deployment (MLflow CR already exists on the cluster)
SKIP_DEPLOYMENT=true bash images/test-run.sh

# Skip cleanup (leave the MLflow CR and role bindings in place after the run)
ARTIFACT_BACKENDS=file SKIP_CLEANUP=true bash images/test-run.sh

# Preserve the seeded deployment for later post-upgrade validation.
SKIP_CLEANUP=true \
bash images/test-run.sh -m pre_upgrade

# Reuse that preserved deployment for post-upgrade checks.
SKIP_DEPLOYMENT=true \
bash images/test-run.sh -m post_upgrade

# Always delete the reused MLflow resources after the post-upgrade run.
SKIP_DEPLOYMENT=true \
CLEANUP_REUSED_RESOURCES=true \
bash images/test-run.sh -m post_upgrade

# Delete reused resources only after a successful post-upgrade run.
SKIP_DEPLOYMENT=true \
CLEANUP_REUSED_RESOURCES=on_success \
bash images/test-run.sh -m post_upgrade
```

If the preserved deployment includes self-deployed PostgreSQL or SeaweedFS,
`CLEANUP_REUSED_RESOURCES=true` or `CLEANUP_REUSED_RESOURCES=on_success`
removes those harness-managed resources too. `on_success` keeps them around when
the run fails. These modes only take effect when `SKIP_CLEANUP=false`.

## Running tests in a container / CI

The test container still runs outside the MLflow pod network namespace, so connectivity follows the
same rules as other out-of-cluster runs: OpenShift uses the MLflow CR `status.url` by default,
while generic Kubernetes uses localhost port-forwarding. Use `FORCE_PORT_FORWARD=true` to force the
localhost path on OpenShift when needed.

```bash
# From the repository root
podman build -f mlflow-tests/images/Dockerfile.konflux -t mlflow-tests:latest .

# --user root is required locally because the host kubeconfig is typically chmod 600.
# This is safe with local podman; OpenShift SCCs prevent root containers in-cluster.
podman run --rm \
  --user root \
  -v $HOME/.kube:/mlflow/.kube:z \
  mlflow-tests:latest
```

The `KUBECONFIG` environment variable defaults to `/mlflow/.kube/config` in the image. If your
kubeconfig lives at a non-standard path, override it: `-v $KUBECONFIG:/mlflow/.kube/config:z`.

## Environment variables

The script is configured entirely via environment variables. Variables can also be set in
`images/.env` (sourced automatically). Run `bash images/test-run.sh --help` for the full list.

### MLflow image

| Variable | Default | Description |
|----------|---------|-------------|
| `MLFLOW_IMAGE` | _(unset)_ | Full image reference for the MLflow server. Overrides `MLFLOW_TAG` when set. |
| `MLFLOW_TAG` | `master` | Image tag appended to `MLFLOW_IMAGE_REPO`. |
| `MLFLOW_IMAGE_REPO` | `quay.io/opendatahub/mlflow` | Image repository used when `MLFLOW_IMAGE` is not set. |
| `MLFLOW_OPERATOR_IMAGE` | `quay.io/opendatahub/mlflow-operator:odh-stable` | Full image reference for the MLflow operator. |

### Storage

| Variable | Default | Description |
|----------|---------|-------------|
| `STORAGE_TYPE` | `file` | Legacy single artifact storage backend. Supported: `file`, `s3`, `externals3`. Prefer `ARTIFACT_BACKENDS`. |
| `BACKEND_STORE` | `sqlite` | Backend store type. Supported: `sqlite`, `postgres`. |
| `REGISTRY_STORE` | `sqlite` | Registry store type. Supported: `sqlite`, `postgres`. |
| `AWS_ACCESS_KEY_ID` | _(unset)_ | S3 access key (`STORAGE_TYPE=s3` only). |
| `AWS_SECRET_ACCESS_KEY` | _(unset)_ | S3 secret key (`STORAGE_TYPE=s3` only). |
| `BUCKET` | _(unset)_ | S3 bucket name (`STORAGE_TYPE=s3` only). |
| `S3_ENDPOINT_URL` | _(unset)_ | S3 endpoint URL (`STORAGE_TYPE=s3` only). |
| `CA_BUNDLE_PATH` | _(unset)_ | PEM bundle for a private-CA S3 endpoint. The container launcher mounts this file read-only. |
| `CA_BUNDLE_CONFIGMAP` | _(unset)_ | Existing ConfigMap containing the PEM bundle for a private-CA S3 endpoint. |
| `DB_HOST` | _(auto)_ | PostgreSQL hostname (when either metadata store uses `postgres`). |
| `DB_PORT` | `5432` | PostgreSQL port (when either metadata store uses `postgres`). |
| `DB_USER` | `mlflow` | PostgreSQL username. Custom values require reused/external PostgreSQL via `SKIP_INFRASTRUCTURE=true`. |
| `DB_PASSWORD` | _(unset)_ | PostgreSQL password. Custom values require reused/external PostgreSQL via `SKIP_INFRASTRUCTURE=true`. |
| `DB_NAME` | `mydatabase` | PostgreSQL database name. Custom values require reused/external PostgreSQL via `SKIP_INFRASTRUCTURE=true`. |
| `DB_SSLMODE` | _(unset)_ | SSL mode for the PostgreSQL connection URI. |

For the self-deployed `s3` backend, the MLflow pod uses the Kubernetes
`minio-service.<namespace>.svc.cluster.local:9000` endpoint. The integration
launcher preserves that endpoint in generated presigned URLs and maps that
hostname to the runner's localhost SeaweedFS port-forward in the
host-networked test container. When SeaweedFS TLS is enabled, the harness also
extracts all `.crt` and `.pem` entries from the configured CA ConfigMap and
configures the test clients to trust them. This lets multipart downloads reach
SeaweedFS without changing the in-cluster endpoint used by MLflow or disabling
certificate verification.

For `externals3`, set `CA_BUNDLE_PATH` or `CA_BUNDLE_CONFIGMAP` when the S3
endpoint uses a private CA. The harness exports the supplied PEM file or the
certificate entries in the ConfigMap to direct artifact downloads, trace-archive
checks, and garbage-collection checks. Otherwise, these clients follow
`DISABLE_TLS`, like the rest of the test configuration.

### Infrastructure image overrides

| Variable | Default | Description |
|----------|---------|-------------|
| `POSTGRES_IMAGE` | _(unset)_ | Override the PostgreSQL container image deployed by the script. |
| `SEAWEEDFS_IMAGE` | _(unset)_ | Override the SeaweedFS container image deployed by the script. |

### Operator / OpenShift

| Variable | Default | Description |
|----------|---------|-------------|
| `DEPLOY_MLFLOW_OPERATOR` | `false` | Set to `true` on OpenShift/OLM clusters to patch the CSV instead of deploying via kustomize. |
| `MLFLOW_OPERATOR_OWNER` | `opendatahub-io` | GitHub owner for CSV manifest download. |
| `MLFLOW_OPERATOR_REPO` | `mlflow-operator` | GitHub repo name for CSV manifest download. |
| `MLFLOW_OPERATOR_BRANCH` | `main` | Branch to pull manifests from for CSV patching. |
| `INFRASTRUCTURE_PLATFORM` | _(auto)_ | Infrastructure overlay: `base` or `openshift`. When unset, the harness inspects `route.openshift.io` and selects `openshift` only if route resources are actually present; otherwise it uses `base`. |
| `FORCE_PORT_FORWARD` | `false` | Force the harness to port-forward the MLflow service to `localhost:8443` even on OpenShift, instead of using the MLflow CR `status.url`. |
| `ARTIFACTS_SERVER` | `false` | Enable the dedicated artifact Deployment. Requires PostgreSQL backend/registry stores, one or more `file`, `s3`, or `externals3` backends, and the `HTTPRoute` CRD. Generic Kubernetes normally uses a direct Service port-forward on `localhost:8444`; its split S3 GC row persists the in-cluster artifact Service DNS name and uses the Service TLS port instead. |
| `ARTIFACTS_SERVER_GATEWAY` | `false` | Also require live OpenShift Gateway acceptance and run tracking-relative rewrite assertions. |

### Skip / control flags

| Variable | Default | Description |
|----------|---------|-------------|
| `SKIP_DEPLOYMENT` | `false` | Skip all cluster deployment and use pre-existing resources. Requires exactly one backend matching the reused MLflow CR. |
| `SKIP_OPERATOR` | `false` | Skip operator deployment only. |
| `SKIP_INFRASTRUCTURE` | `false` | Skip PostgreSQL/SeaweedFS deployment. |
| `SKIP_CLEANUP` | `false` | Leave the deployment in place after the run. By default, failure diagnostics are collected before the harness deletes its cluster-scoped MLflow CR after every suite, including the final suite and interrupted runs. Requires exactly one backend; use it for inspection or later reuse. |
| `CLEANUP_REUSED_RESOURCES` | `false` | With `SKIP_DEPLOYMENT=true` and `SKIP_CLEANUP=false`, control cleanup of reused resources: `false` preserves them, `true` always deletes them, and `on_success` deletes them only after a successful run. |

When `SKIP_DEPLOYMENT=true`, the harness reads `spec.artifactsServer.enabled` and
`spec.serveArtifacts` from the existing MLflow CR before artifact-specific validation,
readiness checks, URI setup, and pytest exports. These values override `ARTIFACTS_SERVER`
and `SERVE_ARTIFACTS` (including the `serve_artifacts` alias); omitted CR fields mean
`false`. Failure to read the CR aborts the run with a failing harness JUnit report.
`ARTIFACTS_SERVER_GATEWAY` still selects Gateway validation, but is effectively
`false` when the reused CR has no dedicated artifact server. Fresh deployments
continue to use the environment flags and validate PostgreSQL deployment settings.

### Other

| Variable | Default | Description |
|----------|---------|-------------|
| `NAMESPACE` | `opendatahub` | Namespace where the MLflow Operator is deployed. |
| `MLFLOW_SA_NAME` | `mlflow-sa` | Service account name created by the operator. |
| `workspaces` | `workspace1-<random>,workspace2-<random>` | Comma-separated list of workspace namespaces to create and test against. |
| `upgrade_test_workspace` | `mlflow-upgrade-test-workspace` | Static workspace namespace for upgrade pytest phases and their RBAC setup. |
| `TRACE_PREPOPULATION_IMAGE` | _(unset)_ | Image containing `mlflow db prepopulate-trace-analytics`; may be newer than the live server. With a self-deployed PostgreSQL/MLflow suite, enables the `trace_analytics_prepopulation` phase. See the [testing guide](../../docs/rhoai-mlflow-testing.md#trace-analytics-prepopulation-validation). |
| `TRACE_PREPOPULATION_SOURCE_REVISION` | _(unset)_ | Required expected Alembic head of the selected source fixture when running the prepopulation phase. Must match the actual database before the test submits any Job. |
| `TRACE_PREPOPULATION_SOURCE_IMAGE` | _(unset)_ | If set, the expected image reference in the live MLflow Deployment. Select separately from the target Job image. |
| `ARTIFACT_BACKENDS` | `file,s3` | Comma-separated artifact backends to run in sequence (`file`, `s3`, `externals3`). Upgrade pytest phases require exactly one value. |
| `TEST_RESULTS_DIR` | `/mlflow/results` | Directory for JUnit XML output. Pytest writes `xunit_report_<storage>.xml` here; pre-pytest harness aborts write the same file so Jenkins still sees a failed `mlflow-e2e` testcase. Diagnostics are kept under `debug/<storage>/` (or `debug/bootstrap/` before a backend is selected); `failure-snapshot.txt` is also copied into that JUnit error body. |
| `DEPLOY_PY` | `<repo>/.github/actions/deploy/deploy.py` | Path to the deploy helper script. |

## Storage configuration

### File storage (default)

Uses SQLite for metadata and a local PVC for artifacts. Suitable for quick local testing.

```bash
STORAGE_TYPE=file BACKEND_STORE=sqlite REGISTRY_STORE=sqlite bash images/test-run.sh
```

Dedicated split serving keeps file artifacts on the PVC but requires remote SQL metadata:

```bash
ARTIFACTS_SERVER=true ARTIFACT_BACKENDS=file \
  BACKEND_STORE=postgres REGISTRY_STORE=postgres \
  bash images/test-run.sh -m "smoke and artifacts_server"
```

The common split-serving smoke checks cover upload, list, and download for file and S3-compatible
destinations. Multipart create/abort checks run only for S3-compatible storage. Normal runs may set
`ARTIFACT_BACKENDS=file,s3`; upgrade phases and `SKIP_CLEANUP=true` remain single-backend flows.

### S3 artifact storage

Requires `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `BUCKET`, and `S3_ENDPOINT_URL` to be set.

```bash
AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... BUCKET=my-bucket S3_ENDPOINT_URL=https://... \
  STORAGE_TYPE=s3 bash images/test-run.sh
```

`deploy.py` enables `spec.traceArchival` automatically only for `s3` or `externals3` when both the backend and registry stores use PostgreSQL (same bucket, `/trace-archive` prefix, schedule `0 0 29 2 *` so the CronJob does not fire during CI). Harness-driven runs default `TRACE_ARCHIVAL_RETENTION=1m` and pass that through to the MLflow CR so the smoke suite can create several traces, persist them as DB-backed spans via OTLP `/v1/traces` (prefixed tracking URI first, then the unprefixed Kind port-forward path), run a Job from the CronJob template, and verify that archive objects appear, traces remain readable, and `SPANS_LOCATION=ARCHIVE_REPO`. S3 rows involving SQLite retain their `ReadWriteOnce` PVC and omit trace archival; the smoke test reads the deployed CR and skips when archival is not enabled.

The same safe PostgreSQL/S3 rows enable `spec.garbageCollection` with the non-firing schedule `0 0 29 2 *`. Its smoke test soft-deletes an experiment containing a run artifact, creates a one-off Job from `mlflow-gc`, and verifies that run and experiment metadata plus the S3 object are permanently removed.

For dedicated artifact serving, the Kind CI launcher installs the pinned `HTTPRoute` CRD before the
operator starts and the harness port-forwards `mlflow-artifacts` for direct workspace-authenticated
upload, list, download, and multipart smoke coverage. Set `ARTIFACTS_SERVER_GATEWAY=true` only on
OpenShift with a working data science Gateway to additionally validate route acceptance and rewrites.
Direct local `test-run.sh` invocations on Kind must apply
`test/crd/httproutes.gateway.networking.k8s.io.yaml` before operator startup; unlike the CI launcher,
`test-run.sh` does not install cluster CRDs.

For the dedicated artifact-server S3 row, the persisted artifact root is
`https://mlflow-artifacts.<namespace>.svc:8443`. The CI launcher maps that hostname to its local
artifact-service port-forward; direct `test-run.sh` use must make the same hostname resolve to
`127.0.0.1` (for example with an `/etc/hosts` entry) before starting the harness.

### PostgreSQL metadata store

Set one or both metadata stores to `postgres`, then configure `DB_HOST`, `DB_PORT`, `DB_USER`,
`DB_PASSWORD`, and `DB_NAME` (via `.env` or environment variables).

```bash
BACKEND_STORE=postgres REGISTRY_STORE=postgres DB_HOST=... DB_PASSWORD=... bash images/test-run.sh
```

### Trace rollup upgrade on OpenShift

The RHOAI 3.5.2 → 3.6.0 scenario exercises MLflow 3.14.0 → 3.17.0 with PostgreSQL.
It checks preservation across two workspaces, automatic schema migration with
the operator-supplied image, experiment tags, the first scheduled rollup, SQL
aggregates, and public analytics. The post-upgrade maintenance test checks
late updates, rebuilds, and repeat runs. See [RHAI-134963](https://redhat.atlassian.net/browse/RHAI-134963).

For both pre-upgrade and post-upgrade, set `OPENSHIFT_TRACE_ROLLUP_UPGRADE=true`,
`BACKEND_STORE=postgres`, and `SKIP_INFRASTRUCTURE=false`. Leave `DB_HOST` unset
in both your environment and `.env` so the harness selects its own PostgreSQL.
Run pre-upgrade with `SKIP_CLEANUP=true` to preserve the deployment. Run
post-upgrade with `SKIP_DEPLOYMENT=true` to reconnect to the PostgreSQL deployment
preserved by pre-upgrade.

Use the same `upgrade_test_workspace` for both phases. Choose a fresh workspace
name if either the primary or isolation namespace belongs to another workload.
The pre-upgrade phase publishes the rollup dataset and source version together
in the workspace's `mlflow-upgrade-test-version` ConfigMap.

For MLflow 3.17+ sources, run the observer from `mlflow-tests/` after pre-upgrade
passes. Use the same cluster and pass your workload namespace and test workspace.

```bash
uv run python -m tests.upgrade.watch_rollup_migration \
  --namespace redhat-ods-applications \
  --workspace mlflow-upgrade-test-workspace
```

Start the upgrade when the observer prints `Ready to monitor`. Run post-upgrade
after the upgrade and observer succeed. The observer fails if it sees scheduling
enabled during migration. If migration succeeds and scheduling resumes without
a confirmed suspension sample, the observer reports suspension as inconclusive
and post-upgrade verification proceeds. For 3.14 → 3.17, skip the observer.

For the natural-aging follow-up, keep the deployment and workspace after the
post-upgrade maintenance test. Wait for the first default 02:00 UTC run after
the recent trace's UTC day has closed for at least 24 hours, then rerun
post-upgrade with `OPENSHIFT_TRACE_ROLLUP_AGING=true`. This verifies scheduled
span-cost publication, then completes the open traces through the public API
and verifies trace-metric publication with a Job from the CronJob template.
If aging validation fails, rerun it on the same deployment and workspace to
reuse its checkpoint.

### Trace rollup smoke

The live `TestTraceRollups` smoke runs on S3-compatible suites that deploy both
MLflow and PostgreSQL through the harness. The deployer sets the rollup CronJob
schedule to `0 0 29 2 *` in `Etc/UTC` for these runs. The smoke test seeds five
traces across two complete historical UTC days, creates a one-off Job from the
CronJob template, then adds two traces on the earlier day and runs a second Job.
It checks the SQL summaries for each day, confirms that the public metrics API
reads both days, and verifies that the
source traces remain readable. It deletes the test Jobs and rollup rows during
teardown. Suites using reused deployments or infrastructure, external PostgreSQL
hosts, or SQLite skip this test.

## Architecture notes

- **Workspace namespaces**: the test creates workspace namespaces (`workspace1`, `workspace2` by
  default) and grants the MLflow service account admin access in each. The `kubernetes-auth` backend
  embedded in the MLflow server checks RBAC in the workspace namespace on every request, so these
  role bindings are required for the tests to pass.

- **Client/server version alignment**: the test client is installed from
  `opendatahub-io/mlflow@master` (pinned in `uv.lock`). The MLflow server image must be built from
  the same commit for the workspace feature probe endpoint to match. Use `MLFLOW_IMAGE` to supply
  a freshly built image when updating the lockfile.
