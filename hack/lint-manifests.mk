# Manifest lint profile registry for kube-linter.
#
# Include from the root Makefile (GNU Make):
#
#     include hack/lint-manifests.mk
#
# One explicit target per deployment context calls the generic engine
# (hack/lint-manifests.sh), which lints exactly one profile per
# invocation and never changes when profiles change. Targets are
# enumerated — not a pattern rule — so a mistyped profile name fails
# with "No rule to make target" instead of linting nothing.
#
# Operator profiles (base, odh, rhoai): the `make deploy-to-platform`
# deployment contexts plus the CI-verified base, rendered with the
# repository's pinned Kustomize. config/overlays/openshift is an
# intermediate covered via the odh/rhoai stacks; overlays/kind and
# .github/test-infra are test infrastructure.
#
# Chart profiles: the value sets documented in
# test/scripts/verify-manifests.sh — the operand's conditional workloads
# (trace archival CronJob, dedicated artifact server, trace rollups
# CronJob) only render under those sets. Value overrides are transcribed
# one single-quoted --set per line, equivalent to the documented
# comma-joined form (later occurrences win in both). The operator always
# overrides the chart's default image and namespace at deploy time
# (internal/controller/helm.go).

LINT_PROFILES := base odh rhoai chart-direct chart-secretref chart-trace-archival chart-artifacts

.PHONY: lint-manifests print-lint-profiles $(addprefix lint-manifests/,$(LINT_PROFILES))

lint-manifests/base:
	bash ./hack/lint-manifests.sh base config/base/kustomization.yaml \
	  sigs.k8s.io/kustomize/kustomize/v5@v5.7.1 build --enable-helm config/base

lint-manifests/odh:
	bash ./hack/lint-manifests.sh odh config/overlays/odh/kustomization.yaml \
	  sigs.k8s.io/kustomize/kustomize/v5@v5.7.1 build --enable-helm config/overlays/odh

lint-manifests/rhoai:
	bash ./hack/lint-manifests.sh rhoai config/overlays/rhoai/kustomization.yaml \
	  sigs.k8s.io/kustomize/kustomize/v5@v5.7.1 build --enable-helm config/overlays/rhoai

lint-manifests/chart-direct:
	bash ./hack/lint-manifests.sh chart-direct charts/mlflow/Chart.yaml \
	  helm.sh/helm/v4/cmd/helm@v4.3.2 template test charts/mlflow --include-crds \
	  --set 'mlflow.backendStoreUri=sqlite:////mlflow/mlflow.db' \
	  --set 'mlflow.readReplicaBackendStoreUri=sqlite:////mlflow/mlflow-read.db' \
	  --set 'mlflow.registryStoreUri=sqlite:////mlflow/mlflow.db'

lint-manifests/chart-secretref:
	bash ./hack/lint-manifests.sh chart-secretref charts/mlflow/Chart.yaml \
	  helm.sh/helm/v4/cmd/helm@v4.3.2 template test charts/mlflow --include-crds \
	  --set 'mlflow.backendStoreUriFrom.secretKeyRef.name=db-creds' \
	  --set 'mlflow.backendStoreUriFrom.secretKeyRef.key=backend-uri' \
	  --set 'mlflow.readReplicaBackendStoreUriFrom.secretKeyRef.name=db-creds' \
	  --set 'mlflow.readReplicaBackendStoreUriFrom.secretKeyRef.key=read-replica-uri' \
	  --set 'mlflow.registryStoreUriFrom.secretKeyRef.name=db-creds' \
	  --set 'mlflow.registryStoreUriFrom.secretKeyRef.key=backend-uri' \
	  --set 'traceRollups.schedulingEnabled=false'

lint-manifests/chart-trace-archival:
	bash ./hack/lint-manifests.sh chart-trace-archival charts/mlflow/Chart.yaml \
	  helm.sh/helm/v4/cmd/helm@v4.3.2 template test charts/mlflow --include-crds \
	  --set 'mlflow.backendStoreUriFrom.secretKeyRef.name=db-creds' \
	  --set 'mlflow.backendStoreUriFrom.secretKeyRef.key=backend-uri' \
	  --set 'mlflow.readReplicaBackendStoreUriFrom.secretKeyRef.name=db-creds' \
	  --set 'mlflow.readReplicaBackendStoreUriFrom.secretKeyRef.key=read-replica-uri' \
	  --set 'mlflow.registryStoreUriFrom.secretKeyRef.name=db-creds' \
	  --set 'mlflow.registryStoreUriFrom.secretKeyRef.key=backend-uri' \
	  --set 'traceRollups.schedulingEnabled=false' \
	  --set 'mlflow.artifactsDestination=s3://bucket/artifacts' \
	  --set 'traceArchival.enabled=true' \
	  --set 'traceArchival.schedule=0 0 * * *' \
	  --set 'traceArchival.location=s3://bucket/trace-archive' \
	  --set 'traceArchival.retention=1m' \
	  --set 'storage.enabled=false'

lint-manifests/chart-artifacts:
	bash ./hack/lint-manifests.sh chart-artifacts charts/mlflow/Chart.yaml \
	  helm.sh/helm/v4/cmd/helm@v4.3.2 template test charts/mlflow --include-crds \
	  --set 'mlflow.backendStoreUri=postgresql://db/mlflow' \
	  --set 'mlflow.serveArtifacts=false' \
	  --set 'artifactsServer.enabled=true' \
	  --set 'artifactsServer.artifactsDestination=s3://bucket/artifacts' \
	  --set 'artifactsServer.artifactRoot=https://mlflow.example.com/mlflow-artifacts/api/2.0/mlflow-artifacts/artifacts'

lint-manifests: ## Lint every manifest profile (all run; fails afterwards)
	@failed=0; for profile in $(LINT_PROFILES); do \
	  $(MAKE) --no-print-directory lint-manifests/$$profile || failed=1; done; exit $$failed

print-lint-profiles: ## Print the lint profile list, one per line
	@printf '%s\n' $(LINT_PROFILES)
