#!/usr/bin/env python3
"""
MLflow Deployment Script for Kubernetes Clusters

This script deploys MLflow operator and creates an MLflow instance with configurable
storage backends (SQLite/PostgreSQL) and artifact storage (file/S3).
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import yaml
from pathlib import Path
from typing import List, Union
from urllib.parse import quote_plus


class MLflowDeployer:
    def __init__(self, args):
        self.args = args
        self.repo_root = Path(__file__).parent.parent.parent.parent
        self.ci_test_infra_root = self.repo_root / ".github" / "test-infra"
        self._tls_ca_bundle_cm = None
        self._ca_tmpdir = None
        self._ca_cert_pem = None

        # Set default endpoints if not provided
        # For externals3 the endpoint is caller-supplied; don't override with the
        # in-cluster SeaweedFS/minio address.
        if not self.args.s3_endpoint and self.args.artifact_storage != "externals3":
            scheme = "https" if self.args.seaweedfs_tls else "http"
            self.args.s3_endpoint = f"{scheme}://minio-service.{self.args.namespace}.svc.cluster.local:9000"

        if not self.args.postgres_host:
            self.args.postgres_host = f"postgres-service.{self.args.namespace}.svc.cluster.local"

        # Apply sslmode default: 'verify-full' when TLS is enabled (validates the
        # server cert against the CA bundle), 'disable' otherwise.
        # None means the caller didn't pass --postgres-sslmode explicitly.
        if self.args.postgres_sslmode is None:
            self.args.postgres_sslmode = "verify-full" if self.args.postgres_tls else "disable"
            print(f"  PostgreSQL sslmode defaulted to '{self.args.postgres_sslmode}'")

        print(f"Repository root: {self.repo_root}")
        print(f"Target namespace: {self.args.namespace}")
        print(f"S3 endpoint: {self.args.s3_endpoint}")
        print(f"PostgreSQL host: {self.args.postgres_host}")

    def ci_test_infra_path(self, *parts: str) -> Path:
        """Return the repo path for CI/local-test-only manifests."""
        return self.ci_test_infra_root.joinpath(*parts)

    def _trace_archival_enabled(self) -> bool:
        """Return whether the test deployment can run archival without sharing its RWO PVC."""
        return (
            self.args.artifact_storage in ("s3", "externals3")
            and self.args.backend_store == "postgres"
            and self.args.registry_store == "postgres"
        )

    def _garbage_collection_enabled(self) -> bool:
        """Return whether the test deployment can run GC against remote storage."""
        return self._trace_archival_enabled()

    def _set_env_file_value(self, path: Path, key: str, value: str, description=None) -> None:
        """Set KEY=value in a params.env file without GNU sed -i (breaks on macOS)."""
        if description:
            print(f"📋 {description}")
        text = path.read_text()
        lines = text.splitlines()
        prefix = f"{key}="
        replaced = False
        for i, line in enumerate(lines):
            if line.startswith(prefix):
                lines[i] = f"{prefix}{value}"
                replaced = True
                break
        if not replaced:
            lines.append(f"{prefix}{value}")
        path.write_text("\n".join(lines) + "\n")

    def _print_and_require_cluster(self) -> None:
        """Show which API kubectl will hit, and refuse OpenShift deploys to localhost."""
        context = self.run_command(
            ["kubectl", "config", "current-context"],
            capture_output=True, check=False,
        )
        server = self.run_command(
            ["kubectl", "config", "view", "--minify",
             "-o", "jsonpath={.clusters[0].cluster.server}"],
            capture_output=True, check=False,
        )
        context_name = (context.stdout or "").strip() if context else ""
        server_url = (server.stdout or "").strip() if server else ""
        print(f"  kubectl context: {context_name or '(unknown)'}")
        print(f"  kubectl server:  {server_url or '(unknown)'}")
        if self.args.platform != "openshift":
            return
        lowered = server_url.lower()
        if (not server_url or "localhost" in lowered or "127.0.0.1" in lowered
                or "[::1]" in lowered):
            raise ValueError(
                "kubectl is not talking to an OpenShift API. "
                "Align it with `oc` before rerunning, for example:\n"
                "  kubectl config current-context\n"
                "  oc whoami --show-server\n"
                "  kubectl config use-context "
                "$(oc config current-context)"
            )

    def run_command(self,
                    cmd: Union[str, List[str]],
                    description=None,
                    check=True,
                    capture_output=False,
                    timeout: int = 300) -> subprocess.CompletedProcess:
        """Run shell command with streaming output to avoid memory issues."""
        if description:
            print(f"📋 {description}")

        # Handle both string and list commands
        if isinstance(cmd, str):
            cmd_str = cmd
            cmd_args = cmd
            shell = True
        else:
            cmd_str = ' '.join(cmd)
            cmd_args = cmd
            shell = False

        # Only print command info if not capturing output silently
        if not capture_output:
            print(f"🔧 Running: {cmd_str}")
            if timeout:
                print(f'⏱️  Timeout: {timeout} seconds')

        process = None
        try:
            # Use Popen for streaming output instead of run() to avoid memory issues
            process = subprocess.Popen(
                cmd_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,  # Merge stderr into stdout
                text=True,
                bufsize=1,  # Line buffered
                universal_newlines=True,
                shell=shell)

            # Use communicate with timeout to enforce timeout properly
            stdout, stderr = process.communicate(timeout=timeout)
            return_code = process.returncode

            # Split into lines for compatibility
            output_lines = stdout.rstrip('\n').split('\n') if stdout.rstrip('\n') else []

            # Print output if not capturing silently
            if not capture_output and output_lines:
                for line in output_lines:
                    print(line, flush=True)

            # Create a mock CompletedProcess for compatibility
            result = subprocess.CompletedProcess(
                args=cmd_args,
                returncode=return_code,
                stdout='\n'.join(output_lines),
                stderr=''  # Already merged into stdout
            )

            if check and return_code != 0:
                raise subprocess.CalledProcessError(
                    return_code, cmd_args, output=result.stdout)

            return result

        except subprocess.TimeoutExpired as e:
            if not capture_output:
                print(f'⏰ Command timed out after {timeout} seconds')
                print(f'❌ Timeout command: {cmd_str}')
            raise
        except subprocess.CalledProcessError as e:
            # Error details already streamed during execution
            if not capture_output:
                print(f'❌ Command failed with exit code {e.returncode}')
            raise
        except Exception as e:
            if not capture_output:
                print(f'❌ Unexpected error running command: {e}')
            if process is not None:
                if process.poll() is None:  # Check if process is still running
                    process.kill()
                process.wait()
            raise

    def create_namespace(self):
        """Create Kubernetes namespace"""
        print(f"🔨 Creating namespace '{self.args.namespace}'...")

        # Check if namespace already exists
        result = self.run_command(
            f"kubectl get namespace {self.args.namespace}",
            check=False, capture_output=True
        )

        if result and result.returncode == 0 and result.stdout and "Active" in result.stdout:
            print(f"✅ Namespace '{self.args.namespace}' already exists")
            return
        create = self.run_command(
            f"kubectl create namespace {self.args.namespace}",
            f"Creating namespace {self.args.namespace}",
            check=False,
        )
        if create and create.returncode == 0:
            return
        combined = ((create.stdout if create else "") or "")
        if "AlreadyExists" in combined:
            print(f"✅ Namespace '{self.args.namespace}' already exists")
            return
        raise RuntimeError(
            f"Failed to create namespace '{self.args.namespace}': {combined.strip()}"
        )

    def generate_tls_certificates(self):
        """Generate TLS certificates for MLflow operator deployment"""
        print("🔐 Generating TLS certificates...")

        kind_overlay = self.ci_test_infra_path("overlays", "kind")
        generate_tls_script = kind_overlay / "generate-tls.sh"

        # Generate certificate and key files
        env = {**os.environ, "NAMESPACE": self.args.namespace}
        subprocess.run(
            [str(generate_tls_script), "generate"],
            check=True, env=env,
        )

        # Verify the files were created
        cert_file = kind_overlay / "tls.crt"
        key_file = kind_overlay / "tls.key"

        if not cert_file.exists():
            raise Exception(f"TLS certificate file was not created: {cert_file}")
        if not key_file.exists():
            raise Exception(f"TLS private key file was not created: {key_file}")

        print(f"✅ TLS certificate generated: {cert_file}")
        print(f"✅ TLS private key generated: {key_file}")

    def cleanup_tls_certificates(self):
        """Clean up TLS resources created for this deployment."""
        print("🧹 Cleaning up TLS resources...")

        if self.args.seaweedfs_tls:
            self.run_command([
                "kubectl", "delete", "secret", "seaweedfs-tls-certs",
                "--ignore-not-found", "-n", self.args.namespace,
            ], capture_output=True)

        if self.args.postgres_tls:
            self.run_command([
                "kubectl", "delete", "secret", "postgres-tls-certs",
                "--ignore-not-found", "-n", self.args.namespace,
            ], capture_output=True)

        # Delete the CA bundle ConfigMap we created (harmless if absent).
        self.run_command([
            "kubectl", "delete", "configmap", "mlflow-ca-bundle",
            "--ignore-not-found", "-n", self.args.namespace,
        ], capture_output=True)

    def deploy_mlflow_operator(self):
        """Deploy MLflow operator using kustomize"""
        print("🚀 Deploying MLflow operator...")

        # Generate TLS certificates before building with kustomize
        self.generate_tls_certificates()

        # Render a temporary sibling overlay so command-line overrides never
        # rewrite the checkout's params.env for the next invocation.
        kind_overlay = self.ci_test_infra_path("overlays", "kind")
        render_overlay = Path(tempfile.mkdtemp(
            prefix="kind-render-", dir=kind_overlay.parent,
        ))
        try:
            shutil.copytree(kind_overlay, render_overlay, dirs_exist_ok=True)
            render_params_env = render_overlay / "params.env"
            print(f"📝 Updating isolated operator params in {render_params_env}")

            self._set_env_file_value(
                render_params_env, "NAMESPACE", self.args.namespace,
                f"Setting operator namespace to {self.args.namespace}",
            )
            self._set_env_file_value(
                render_params_env, "MLFLOW_OPERATOR_IMAGE", self.args.mlflow_operator_image,
                f"Setting operator image to {self.args.mlflow_operator_image}",
            )
            if self.args.mlflow_image:
                self._set_env_file_value(
                    render_params_env, "MLFLOW_IMAGE", self.args.mlflow_image,
                    f"Setting configured MLflow image to {self.args.mlflow_image}",
                )
            if self.args.mlflow_url:
                # The Kind overlay re-bakes this into the operator Deployment.
                self._set_env_file_value(
                    render_params_env, "mlflow-url", self.args.mlflow_url,
                    f"Setting external MLflow URL to {self.args.mlflow_url}",
                )

            quoted_repo_root = shlex.quote(str(self.repo_root))
            quoted_namespace = shlex.quote(self.args.namespace)
            quoted_kind_overlay = shlex.quote(str(render_overlay))
            cmd = (
                f"cd {quoted_repo_root} && "
                f"export NAMESPACE={quoted_namespace} && "
                f"kustomize build {quoted_kind_overlay} | envsubst | kubectl apply -f -"
            )
            self.run_command(cmd, "Deploying MLflow operator")
        finally:
            shutil.rmtree(render_overlay, ignore_errors=True)

        # Wait for operator to be ready (now in the correct namespace)
        print("⏳ Waiting for MLflow operator to be ready...")
        try:
            self.run_command(
                "kubectl wait --for=condition=available deployment/mlflow-operator-controller-manager "
                f"--timeout=300s -n {self.args.namespace}",
                "Waiting for operator deployment"
            )
            self.run_command(
                "kubectl rollout status deployment/mlflow-operator-controller-manager "
                f"--timeout=300s -n {self.args.namespace}",
                "Waiting for operator rollout to complete"
            )
        except Exception as e:
            print(f"❌ MLflow operator deployment failed to become ready: {e}")
            self.debug_deployment("mlflow-operator-controller-manager", self.args.namespace)
            raise

    def mlflow_image_pull_policy(self):
        """Select an MLflow image pull policy that matches how the image is delivered."""
        if self.args.mlflow_image and self.args.mlflow_image.startswith("localhost/"):
            return "IfNotPresent"
        return "Always"

    def create_postgres_secret(self):
        """Create or update the PostgreSQL credentials secret."""
        print("🔐 Creating PostgreSQL credentials secret...")

        # URL-encode credentials to handle special characters like @, /, :, ;
        encoded_user = quote_plus(self.args.postgres_user)
        encoded_pass = quote_plus(self.args.postgres_password)

        sslmode_param = f"?sslmode={self.args.postgres_sslmode}" if self.args.postgres_sslmode else ""
        backend_uri = f"postgresql://{encoded_user}:{encoded_pass}@{self.args.postgres_host}:{self.args.postgres_port}/{self.args.postgres_backend_db}{sslmode_param}"
        registry_uri = f"postgresql://{encoded_user}:{encoded_pass}@{self.args.postgres_host}:{self.args.postgres_port}/{self.args.postgres_registry_db}{sslmode_param}"

        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": "mlflow-db-credentials",
                "namespace": self.args.namespace,
            },
            "type": "Opaque",
            "stringData": {
                "backend-store-uri": backend_uri,
                "registry-store-uri": registry_uri,
            },
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as secret_file:
            yaml.safe_dump(secret, secret_file)
            secret_file.flush()
            self.run_command(
                ["kubectl", "apply", "-f", secret_file.name],
                "Applying PostgreSQL credentials secret",
                capture_output=True,
            )

    def create_s3_secret(self):
        """Create S3/AWS credentials secret"""
        print("🔐 Creating S3 credentials secret...")

        # Delete existing secret if it exists
        self.run_command([
            "kubectl", "delete", "secret", "aws-credentials",
            "--ignore-not-found", "-n", self.args.namespace
        ], capture_output=True)

        cmd = [
            "kubectl", "create", "secret", "generic", "aws-credentials",
            f"--from-literal=AWS_ACCESS_KEY_ID={self.args.s3_access_key}",
            f"--from-literal=AWS_SECRET_ACCESS_KEY={self.args.s3_secret_key}",
        ]
        if self.args.s3_region:
            cmd.append(f"--from-literal=AWS_DEFAULT_REGION={self.args.s3_region}")
        cmd += ["-n", self.args.namespace]
        self.run_command(cmd, "Creating S3 credentials secret", capture_output=True)

    def _ensure_ca(self):
        """Generate a self-signed CA key+cert (once) for signing server certificates.

        The CA cert PEM is stored in self._ca_cert_pem and used as the single
        trust anchor in the CA bundle ConfigMap.
        """
        if self._ca_tmpdir:
            return
        self._ca_tmpdir = tempfile.TemporaryDirectory(prefix="mlflow-ca-")
        ca_dir = self._ca_tmpdir.name
        ca_key = f"{ca_dir}/ca.key"
        ca_cert = f"{ca_dir}/ca.crt"
        self.run_command([
            "openssl", "req", "-new", "-x509", "-days", "3650", "-nodes",
            "-subj", "/CN=mlflow-test-ca",
            "-keyout", ca_key,
            "-out", ca_cert,
        ], "Generating CA certificate", capture_output=True)
        with open(ca_cert) as f:
            self._ca_cert_pem = f.read()
        print("🔐 CA certificate generated")

    def _create_tls_secret(self, secret_name: str, cn: str,
                           cert_filename: str = "tls.crt",
                           key_filename: str = "tls.key",
                           extra_sans: list = None):
        """Generate a server cert signed by the internal CA and create a K8s Secret.

        Calls _ensure_ca() to create the CA if it doesn't exist yet.
        SANs always include DNS:cn plus any extra_sans.
        """
        self._ensure_ca()
        sans = [f"DNS:{cn}"] + (extra_sans or [])
        san_str = ",".join(sans)
        print(f"🔐 Generating CA-signed cert (CN={cn}, SANs={san_str}) for {secret_name}...")
        with tempfile.TemporaryDirectory() as tmpdir:
            key_path = f"{tmpdir}/{key_filename}"
            csr_path = f"{tmpdir}/server.csr"
            cert_path = f"{tmpdir}/{cert_filename}"
            ext_path = f"{tmpdir}/ext.cnf"

            with open(ext_path, "w") as f:
                f.write(f"subjectAltName={san_str}\n")

            self.run_command([
                "openssl", "req", "-new", "-nodes",
                "-subj", f"/CN={cn}",
                "-keyout", key_path,
                "-out", csr_path,
            ], capture_output=True)

            self.run_command([
                "openssl", "x509", "-req", "-days", "3650",
                "-CA", f"{self._ca_tmpdir.name}/ca.crt",
                "-CAkey", f"{self._ca_tmpdir.name}/ca.key",
                "-CAcreateserial",
                "-extfile", ext_path,
                "-in", csr_path,
                "-out", cert_path,
            ], f"Signing cert for {cn}", capture_output=True)

            self.run_command([
                "kubectl", "delete", "secret", secret_name,
                "--ignore-not-found", "-n", self.args.namespace,
            ], capture_output=True)

            self.run_command([
                "kubectl", "create", "secret", "generic", secret_name,
                f"--from-file={cert_filename}={cert_path}",
                f"--from-file={key_filename}={key_path}",
                "-n", self.args.namespace,
            ], f"Creating TLS Secret {secret_name}", capture_output=True)

    def _create_infra_ca_bundle(self, combined_pem: str):
        """Create an mlflow-ca-bundle ConfigMap directly in the target namespace."""
        cm_name = "mlflow-ca-bundle"
        self.run_command([
            "kubectl", "delete", "configmap", cm_name,
            "--ignore-not-found", "-n", self.args.namespace,
        ], capture_output=True)
        self.run_command([
            "kubectl", "create", "configmap", cm_name,
            f"--from-literal=ca-bundle.crt={combined_pem}",
            "-n", self.args.namespace,
        ], f"Creating {cm_name} ConfigMap with combined TLS CA certs",
            capture_output=True)
        self._tls_ca_bundle_cm = cm_name

    def deploy_seaweedfs(self):
        """Deploy SeaweedFS for S3-compatible storage"""
        print("🌊 Deploying SeaweedFS...")

        if self.args.seaweedfs_tls:
            self._create_tls_secret(
                "seaweedfs-tls-certs", cn="minio-service",
                cert_filename="tls.crt", key_filename="tls.key",
                extra_sans=[
                    f"DNS:minio-service.{self.args.namespace}",
                    f"DNS:minio-service.{self.args.namespace}.svc",
                    f"DNS:minio-service.{self.args.namespace}.svc.cluster.local",
                ],
            )
            platform_overlay = "openshift-tls" if self.args.platform == "openshift" else "tls"
        else:
            platform_overlay = "openshift" if self.args.platform == "openshift" else "base"

        seaweedfs_path = self.ci_test_infra_path("seaweedfs", platform_overlay)
        seaweedfs_params_env = self.ci_test_infra_path("seaweedfs", "base", "params.env")

        self._set_env_file_value(
            seaweedfs_params_env, "SEAWEEDFS_IMAGE", self.args.seaweedfs_image,
            f"Setting seaweedfs image to {self.args.seaweedfs_image}",
        )


        # SeaweedFS receives the target namespace through substitutions below,
        # not from the Kind overlay params.env.
        print(f"📝 SeaweedFS will deploy to namespace '{self.args.namespace}'")

        # Idempotency: delete Deployment before PVC so the pod releases the
        # pvc-protection finalizer, then start fresh with a clean filer database.
        self.run_command([
            "kubectl", "delete", "deployment", "seaweedfs",
            "--ignore-not-found", "-n", self.args.namespace,
        ], capture_output=True)
        self.run_command([
            "kubectl", "wait", "--for=delete", "pod", "-l", "app=seaweedfs",
            "--timeout=60s", "-n", self.args.namespace,
        ], check=False, capture_output=True)
        self.run_command([
            "kubectl", "delete", "pvc", "seaweedfs-pvc",
            "--ignore-not-found", "-n", self.args.namespace,
        ], capture_output=True)

        # Delete existing job if it exists (jobs are immutable)
        print("🧹 Cleaning up existing SeaweedFS job...")
        self.run_command([
            "kubectl", "delete", "job", "init-seaweedfs",
            "--ignore-not-found", "-n", self.args.namespace,
        ], capture_output=True)

        # Create the s3config Secret with actual credentials before the
        # Deployment so the volume is ready when SeaweedFS starts.
        print("📋 Creating seaweedfs-s3config Secret with runtime credentials")
        s3_config = json.dumps({
            "identities": [{
                "name": self.args.s3_access_key,
                "credentials": [{
                    "accessKey": self.args.s3_access_key,
                    "secretKey": self.args.s3_secret_key,
                }],
                "actions": ["Admin"],
            }]
        })
        dry_run = subprocess.run(
            ["kubectl", "create", "secret", "generic", "seaweedfs-s3config",
             f"--from-literal=s3.json={s3_config}",
             "-n", self.args.namespace,
             "--dry-run=client", "-o", "yaml"],
            capture_output=True, text=True, check=True,
        )
        subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=dry_run.stdout,
            capture_output=True, text=True, check=True,
        )

        # Build and apply manifests, filtering out Secrets that deploy.py manages
        # directly (seaweedfs-s3config and aws-credentials). Without this filter
        # the kustomize base defaults would overwrite caller-supplied credentials.
        print("📋 Deploying SeaweedFS")
        kustomize_out = subprocess.run(
            ["kustomize", "build", str(seaweedfs_path)],
            capture_output=True, text=True, check=True,
        )
        substitutions = {
            "$NAMESPACE": self.args.namespace,
            "$APPLICATION_CRD_ID": "mlflow-pipelines",
            "$PROFILE_NAMESPACE_LABEL": "mlflow-profile",
            "$S3_BUCKET": self.args.s3_bucket,
        }
        manifests = kustomize_out.stdout
        for var, val in substitutions.items():
            manifests = manifests.replace(var, val)

        managed_secrets = {"seaweedfs-s3config", "aws-credentials"}
        manifest_docs = list(yaml.safe_load_all(manifests))
        manifests = "\n---\n".join(
            yaml.safe_dump(doc, default_flow_style=False, sort_keys=False).rstrip()
            for doc in manifest_docs if doc and not (
                isinstance(doc, dict)
                and doc.get("kind") == "Secret"
                and doc.get("metadata", {}).get("name") in managed_secrets
            )
        ) + "\n"

        subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=manifests, text=True, check=True,
            capture_output=True,
        )

        # Wait for SeaweedFS to be ready
        try:
            # First wait for deployment to be created
            self.wait_for_deployment_to_exist("seaweedfs", self.args.namespace)

            # Then wait for it to become available
            print("⏳ Waiting for SeaweedFS deployment to become available...")
            self.run_command(
                f"kubectl wait --for=condition=available deployment/seaweedfs "
                f"--timeout=300s -n {self.args.namespace}",
                "Waiting for SeaweedFS deployment to be available"
            )
        except Exception as e:
            print(f"❌ SeaweedFS deployment failed to become ready: {e}")
            self.debug_deployment("seaweedfs", self.args.namespace)
            raise

        # Wait for the init job to complete (increased timeout for SeaweedFS startup)
        print("⏳ Waiting for SeaweedFS initialization to complete...")
        try:
            self.run_command(
                f"kubectl wait --for=condition=complete job/init-seaweedfs "
                f"--timeout=400s -n {self.args.namespace}",
                "Waiting for SeaweedFS initialization job",
                timeout=400
            )
        except Exception as e:
            print(f"❌ SeaweedFS initialization job failed to complete: {e}")
            # Debug the init job (though it's a job, not a deployment with pods using app= label)
            # We'll check the job status specifically
            try:
                print("🔍 Debugging SeaweedFS initialization job...")
                job_status = self.run_command(
                    f"kubectl describe job init-seaweedfs -n {self.args.namespace}",
                    check=False, capture_output=True
                )
                if job_status and job_status.stdout:
                    print(f"📋 SeaweedFS init job status:")
                    print(job_status.stdout)
                else:
                    print("❌ No job status available or job not found")

                # Also try to get pod logs for the job using multiple label selectors
                print("🔍 Looking for SeaweedFS job pods...")
                job_pods = self.get_pods_with_label_selector("job-name=init-seaweedfs", self.args.namespace)

                # If that doesn't work, try alternative selectors
                if not job_pods:
                    print("🔍 Trying alternative label selector...")
                    job_pods = self.get_pods_with_label_selector("controller-uid", self.args.namespace)
                    # Filter pods that contain 'seaweedfs' in the name
                    job_pods = [pod for pod in job_pods if 'seaweedfs' in pod]

                if job_pods:
                    print(f"📋 Found {len(job_pods)} SeaweedFS job pod(s)")
                    for pod_name in job_pods:
                        print(f"📋 SeaweedFS init job pod logs for {pod_name}:")
                        logs = self.get_pod_logs(pod_name, self.args.namespace)
                        if logs:
                            print(logs)
                        else:
                            print("❌ No logs available for this pod")
                else:
                    print("❌ No SeaweedFS job pods found")

                # Additional debugging for SeaweedFS service issues
                print("🔍 Debugging SeaweedFS service and deployment...")

                # Check if minio-service exists and get its endpoints
                print("📋 Checking minio-service:")
                minio_svc = self.run_command(
                    f"kubectl get service minio-service -n {self.args.namespace} -o wide",
                    check=False, capture_output=True
                )
                if minio_svc and minio_svc.stdout:
                    print(minio_svc.stdout)
                else:
                    print("❌ minio-service not found")

                # Check if service endpoints are populated
                print("📋 Checking minio-service endpoints:")
                minio_endpoints = self.run_command(
                    f"kubectl get endpoints minio-service -n {self.args.namespace} -o yaml",
                    check=False, capture_output=True
                )
                if minio_endpoints and minio_endpoints.stdout:
                    print(minio_endpoints.stdout)
                else:
                    print("❌ minio-service endpoints not found")

                # Check seaweedfs service endpoints too
                print("📋 Checking seaweedfs service endpoints:")
                seaweed_endpoints = self.run_command(
                    f"kubectl get endpoints seaweedfs -n {self.args.namespace} -o yaml",
                    check=False, capture_output=True
                )
                if seaweed_endpoints and seaweed_endpoints.stdout:
                    print(seaweed_endpoints.stdout)
                else:
                    print("❌ seaweedfs service endpoints not found")

                # Check SeaweedFS pod status and logs
                print("📋 Checking SeaweedFS pods:")
                seaweedfs_pods = self.get_pods_for_deployment("seaweedfs", self.args.namespace)
                if seaweedfs_pods:
                    for pod_name in seaweedfs_pods:
                        print(f"📋 SeaweedFS pod {pod_name} status:")
                        pod_status = self.run_command(
                            f"kubectl get pod {pod_name} -n {self.args.namespace} -o wide",
                            check=False, capture_output=True
                        )
                        if pod_status and pod_status.stdout:
                            print(pod_status.stdout)

                        # Get SeaweedFS logs
                        print(f"📋 SeaweedFS pod {pod_name} logs:")
                        pod_logs = self.get_pod_logs(pod_name, self.args.namespace)
                        if pod_logs:
                            print(pod_logs)

                        # Check readiness probe status for this pod
                        print(f"📋 Checking readiness probe events for {pod_name}:")
                        pod_events = self.run_command(
                            f"kubectl get events --field-selector involvedObject.name={pod_name} "
                            f"-n {self.args.namespace} --sort-by='.lastTimestamp'",
                            check=False, capture_output=True
                        )
                        if pod_events and pod_events.stdout:
                            print(pod_events.stdout)

                        # Test direct pod connectivity (bypass service)
                        print(f"📋 Testing direct pod connectivity for {pod_name}:")
                        pod_ip = self.run_command(
                            f"kubectl get pod {pod_name} -n {self.args.namespace} -o jsonpath='{{.status.podIP}}'",
                            check=False, capture_output=True
                        )
                        if pod_ip and pod_ip.stdout:
                            print(f"Pod IP: {pod_ip.stdout}")
                            direct_test = self.run_command(
                                f"kubectl run debug-pod-direct --rm -i --restart=Never "
                                f"--image=curlimages/curl -n {self.args.namespace} "
                                f"-- curl -v --connect-timeout 10 http://{pod_ip.stdout}:8333/",
                                check=False, capture_output=True, timeout=60
                            )
                            if direct_test and direct_test.stdout:
                                print(f"📋 Direct pod connectivity test result:")
                                print(direct_test.stdout)

                # Try to manually test the minio-service endpoint
                print("🔍 Testing minio-service endpoint manually:")
                endpoint_test = self.run_command(
                    f"kubectl run test-pod --rm -i --restart=Never "
                    f"--image=alpine/curl:latest -n {self.args.namespace} "
                    f"-- curl -v --connect-timeout 10 http://minio-service.{self.args.namespace}:9000/",
                    check=False, capture_output=True, timeout=60
                )
                if endpoint_test and endpoint_test.stdout:
                    print(f"📋 Endpoint test result:")
                    print(endpoint_test.stdout)

                # Test service connectivity using the cluster DNS
                print("🔍 Testing cluster DNS resolution:")
                dns_test = self.run_command(
                    f"kubectl run dns-test --rm -i --restart=Never "
                    f"--image=busybox -n {self.args.namespace} "
                    f"-- nslookup minio-service.{self.args.namespace}.svc.cluster.local",
                    check=False, capture_output=True, timeout=60
                )
                if dns_test and dns_test.stdout:
                    print(f"📋 DNS resolution test result:")
                    print(dns_test.stdout)

                # List all pods in the namespace to see what's available
                print("🔍 Listing all pods in namespace for debugging:")
                all_pods = self.run_command(
                    f"kubectl get pods -n {self.args.namespace}",
                    check=False, capture_output=True
                )
                if all_pods and all_pods.stdout:
                    print(all_pods.stdout)
            except Exception as debug_e:
                print(f"❌ Failed to debug SeaweedFS init job: {debug_e}")
            raise

    def deploy_postgres(self):
        """Deploy PostgreSQL for database storage"""
        print("🐘 Deploying PostgreSQL...")

        if self.args.postgres_tls:
            self._create_tls_secret(
                "postgres-tls-certs", cn="postgres-service",
                cert_filename="server.crt", key_filename="server.key",
                extra_sans=[
                    f"DNS:postgres-service.{self.args.namespace}",
                    f"DNS:postgres-service.{self.args.namespace}.svc",
                    f"DNS:postgres-service.{self.args.namespace}.svc.cluster.local",
                ],
            )
            platform_overlay = "openshift-tls" if self.args.platform == "openshift" else "tls"
        else:
            platform_overlay = "openshift" if self.args.platform == "openshift" else "base"
        postgres_path = self.ci_test_infra_path("postgres", platform_overlay)
        postgres_params_env = self.ci_test_infra_path("postgres", "base", "params.env")

        self._set_env_file_value(
            postgres_params_env, "POSTGRES_IMAGE", self.args.postgres_image,
            f"Setting postgres image to {self.args.postgres_image}",
        )

        # Note: PostgreSQL overlay doesn't use namespace parameter, so we apply directly to target namespace
        cmd = f"cd {postgres_path} && kustomize build . | kubectl apply -n {self.args.namespace} -f -"
        self.run_command(cmd, "Deploying PostgreSQL")

        # Wait for PostgreSQL to be ready
        try:
            # First wait for deployment to be created
            self.wait_for_deployment_to_exist("postgres-deployment", self.args.namespace)

            # Then wait for it to become available
            print("⏳ Waiting for PostgreSQL deployment to become available...")
            self.run_command(
                f"kubectl wait --for=condition=available deployment/postgres-deployment "
                f"--timeout=300s -n {self.args.namespace}",
                "Waiting for PostgreSQL deployment to be available"
            )

        except Exception as e:
            print(f"❌ PostgreSQL deployment failed to become ready: {e}")
            self.debug_deployment("postgres-deployment", self.args.namespace)
            raise

    def deploy_mlflow(self):
        """Create MLflow Custom Resource with configured options"""
        print("📝 Creating MLflow Custom Resource...")

        # Determine storage configuration
        use_postgres_backend = self.args.backend_store == "postgres"
        use_postgres_registry = self.args.registry_store == "postgres"
        use_s3_artifacts = self.args.artifact_storage in ("s3", "externals3")
        enable_trace_archival = self._trace_archival_enabled()
        enable_garbage_collection = self._garbage_collection_enabled()

        # Nothing to wait for here — _setup_tls_ca_bundle (called below, after all
        # infra certs are gathered) handles the propagation wait internally.

        # Base CR structure
        mlflow_cr = {
            "apiVersion": "mlflow.opendatahub.io/v1",
            "kind": "MLflow",
            "metadata": {
                "name": "mlflow",
                "namespace": self.args.namespace
            },
            "spec": {},
        }
        if not self.args.use_operator_mlflow_image:
            mlflow_cr["spec"]["image"] = {
                "image": self.args.mlflow_image,
                "imagePullPolicy": self.mlflow_image_pull_policy(),
            }

        # Configure backend store
        if use_postgres_backend:
            mlflow_cr["spec"]["backendStoreUriFrom"] = {
                "name": "mlflow-db-credentials",
                "key": "backend-store-uri"
            }
            if getattr(self.args, "trace_rollups_smoke", False):
                mlflow_cr["spec"]["traceRollups"] = {
                    "schedule": "0 0 29 2 *",
                    "timeZone": "Etc/UTC",
                }
        else:
            mlflow_cr["spec"]["backendStoreUri"] = self.args.backend_store_uri

        # Configure registry store
        if use_postgres_registry:
            mlflow_cr["spec"]["registryStoreUriFrom"] = {
                "name": "mlflow-db-credentials",
                "key": "registry-store-uri"
            }
        else:
            mlflow_cr["spec"]["registryStoreUri"] = self.args.registry_store_uri

        # Configure artifact storage
        if use_s3_artifacts:
            # For S3 storage, use original serve_artifacts setting
            mlflow_cr["spec"]["serveArtifacts"] = str(self.args.serve_artifacts).lower() == "true"

            s3_destination = f"s3://{self.args.s3_bucket}/artifacts"
            mlflow_cr["spec"]["artifactsDestination"] = s3_destination

            # Set defaultArtifactRoot when not serving artifacts
            if self.args.serve_artifacts == "false":
                mlflow_cr["spec"]["defaultArtifactRoot"] = f"s3://{self.args.s3_bucket}/artifacts/runs"

            # Add S3 environment variables
            mlflow_cr["spec"]["envFrom"] = [{
                "secretRef": {"name": "aws-credentials"}
            }]
            # For in-cluster s3 (SeaweedFS) the endpoint is always set.
            # For externals3 only inject the endpoint override when explicitly provided;
            # real AWS endpoints must not be overridden.
            if self.args.s3_endpoint:
                mlflow_cr["spec"].setdefault("env", []).append(
                    {"name": "MLFLOW_S3_ENDPOINT_URL", "value": self.args.s3_endpoint}
                )

            if enable_trace_archival:
                # Use a non-firing schedule; tests create live Jobs from the CronJob template.
                mlflow_cr["spec"]["traceArchival"] = {
                    "enabled": True,
                    "schedule": "0 0 29 2 *",
                    "location": f"s3://{self.args.s3_bucket}/trace-archive",
                    "retention": self.args.trace_archival_retention,
                    "maxTracesPerPass": 1000,
                }
            if enable_garbage_collection:
                # A smoke test manually instantiates this CronJob's template.
                mlflow_cr["spec"]["garbageCollection"] = {"schedule": "0 0 29 2 *"}
        else:
            # File-based artifact storage
            # File storage is served by tracking unless the dedicated server owns it.
            if self.args.artifacts_destination.startswith("file://"):
                if self.args.serve_artifacts == "false" and not self.args.artifacts_server:
                    print("⚠️  Warning: Forcing serveArtifacts=true because file-based storage requires it")
                    mlflow_cr["spec"]["serveArtifacts"] = True
                else:
                    mlflow_cr["spec"]["serveArtifacts"] = not self.args.artifacts_server
            else:
                # Non-file storage (e.g., hdfs://, etc.) - use original serve_artifacts value
                mlflow_cr["spec"]["serveArtifacts"] = str(self.args.serve_artifacts).lower() == "true"

            mlflow_cr["spec"]["artifactsDestination"] = self.args.artifacts_destination

            # Only set defaultArtifactRoot when not serving artifacts AND not using file:// storage
            if (self.args.serve_artifacts == "false" and
                not self.args.artifacts_destination.startswith("file://")):
                # For non-file storage, defaultArtifactRoot should be a subdirectory
                mlflow_cr["spec"]["defaultArtifactRoot"] = f"{self.args.artifacts_destination}/runs"

        if self.args.artifacts_server:
            mlflow_cr["spec"]["serveArtifacts"] = False
            mlflow_cr["spec"].pop("defaultArtifactRoot", None)
            mlflow_cr["spec"]["artifactsServer"] = {"enabled": True}

        selector = (self.args.workspace_label_selector or "").strip()
        if selector:
            try:
                selector_obj = json.loads(selector)

                if not isinstance(selector_obj, dict):
                    raise ValueError("workspace label selector must deserialize to an object")

                match_labels = selector_obj.get("matchLabels") or {}
                match_expressions = selector_obj.get("matchExpressions") or []
                if not isinstance(match_labels, dict):
                    raise ValueError("matchLabels must be an object")
                if not isinstance(match_expressions, list):
                    raise ValueError("matchExpressions must be a list")
                if not match_labels and not match_expressions:
                    raise ValueError(
                        "workspace label selector must include non-empty matchLabels or matchExpressions"
                    )

                mlflow_cr["spec"]["workspaceLabelSelector"] = selector_obj
            except Exception as e:
                raise ValueError(f"invalid --workspace-label-selector: {e}") from e

        # Add storage for local file/sqlite backends
        if not use_postgres_backend or not use_postgres_registry or not use_s3_artifacts:
            mlflow_cr["spec"]["storage"] = {
                "accessModes": ["ReadWriteOnce"],
                "resources": {
                    "requests": {
                        "storage": "10Gi"
                    }
                }
            }

        # Set up the CA trust anchor for TLS endpoints.  Three paths:
        #  1. Caller supplied --ca-bundle-configmap: use it directly.
        #  2. Caller supplied --ca-bundle-path: create a ConfigMap from the file.
        #  3. Self-signed certs generated above: combine into a bundle ConfigMap.
        if self.args.ca_bundle_configmap:
            self._tls_ca_bundle_cm = self.args.ca_bundle_configmap
        elif self.args.ca_bundle_path:
            with open(self.args.ca_bundle_path) as f:
                ca_pem = f.read()
            self._create_infra_ca_bundle(ca_pem)
        elif self._ca_cert_pem:
            self._create_infra_ca_bundle(self._ca_cert_pem)

        if self._tls_ca_bundle_cm:
            mlflow_cr["spec"]["caBundleConfigMap"] = {"name": self._tls_ca_bundle_cm}

        # Write CR to file
        cr_file = Path("/tmp/mlflow-cr.yaml")
        with open(cr_file, 'w') as f:
            yaml.dump(mlflow_cr, f, default_flow_style=False)

        print("Generated MLflow CR:")
        print(yaml.dump(mlflow_cr, default_flow_style=False))

        # Apply the CR
        self.run_command(f"kubectl apply -f {cr_file}", "Creating MLflow CR")

        # Wait for MLflow deployment to be created first
        try:
            self.wait_for_deployment_to_exist("mlflow", self.args.namespace)
        except Exception as e:
            print(f"❌ MLflow deployment creation failed: {e}")
            self._debug_operator_logs()
            raise

        # Then wait for MLflow to be available
        print("⏳ Waiting for MLflow to be available...")
        try:
            self.wait_for_mlflow_ready()
        except Exception as e:
            print(f"❌ MLflow deployment failed to become available: {e}")
            self._debug_mlflow_deployment()
            raise

    def _debug_operator_logs(self):
        """Debug MLflow operator when deployment creation fails"""
        print("🔍 Debugging MLflow operator...")

        # Debug the operator deployment
        self.debug_deployment("mlflow-operator-controller-manager", self.args.namespace)

        # Also debug operator pods specifically using their label selector
        print("\n🔍 Debugging operator pods with label selector...")
        pod_names = self.get_pods_with_label_selector("control-plane=controller-manager", self.args.namespace)

        if pod_names:
            for pod_name in pod_names:
                print(f"\n🔍 Debugging operator pod: {pod_name}")

                # Get pod description
                try:
                    pod_description = self.run_command(
                        f"kubectl describe pod {pod_name} -n {self.args.namespace}",
                        check=False, capture_output=True
                    )
                    if pod_description and pod_description.stdout:
                        print(f"📋 Operator pod description for {pod_name}:")
                        print(pod_description.stdout)
                except Exception as e:
                    print(f"❌ Failed to get operator pod description for {pod_name}: {e}")

                # Get logs if pod is ready for logs
                if self.is_pod_ready_for_logs(pod_name, self.args.namespace):
                    logs = self.get_pod_logs(pod_name, self.args.namespace)
                    if logs:
                        print(f"📋 Operator logs for {pod_name}:")
                        print(logs)
        else:
            print("❌ No operator pods found with control-plane=controller-manager label")

        # Check MLflow CR status (specific to operator debugging)
        try:
            print("\n📋 MLflow CR status:")
            cr_status = self.run_command(
                f"kubectl describe mlflow mlflow -n {self.args.namespace}",
                check=False, capture_output=True
            )
            if cr_status and cr_status.stdout:
                print(cr_status.stdout)
            else:
                print("No MLflow CR found")
        except Exception as e:
            print(f"❌ Failed to get MLflow CR status: {e}")

    def _debug_mlflow_deployment(self):
        """Debug MLflow deployment when it fails to become available"""
        print("🔍 Debugging MLflow deployment...")

        # Use the common debug deployment method for MLflow
        self.debug_deployment("mlflow", self.args.namespace)

    def setup_port_forward(self):
        """Setup port forwarding for MLflow service"""
        print("🌐 Setting up port forwarding...")

        # Check if service exists
        try:
            svc_output = self.run_command(
                f"kubectl get service mlflow -n {self.args.namespace} -o yaml",
                capture_output=True
            )
            if not svc_output:
                print("❌ MLflow service not found")
                return
        except Exception:
            print("❌ MLflow service not found")
            return

        print("🎯 MLflow is ready! To access it, run the following command:")
        print(f"   kubectl port-forward service/mlflow 8080:5000 -n {self.args.namespace}")
        print("   Then visit: http://localhost:8080")


    def get_pods_for_deployment(self, deployment_name, namespace):
        """Get pod names using the deployment's selector, not the Deployment name."""
        try:
            app_label = self.run_command(
                f"kubectl get deploy {deployment_name} -n {namespace} "
                f"-o jsonpath='{{.spec.selector.matchLabels.app}}'",
                check=False, capture_output=True
            )
            selector = (
                app_label.stdout.strip()
                if app_label and app_label.returncode == 0 and app_label.stdout
                else deployment_name
            )
            return self.get_pods_with_label_selector(f"app={selector}", namespace)
        except Exception as e:
            print(f"❌ Failed to get pods for deployment {deployment_name}: {e}")
            return []

    def get_pods_with_label_selector(self, label_selector, namespace):
        """Get pod names for a given label selector"""
        try:
            pod_names = self.run_command(
                f"kubectl get pods -l {label_selector} -n {namespace} "
                f"-o jsonpath='{{.items[*].metadata.name}}'",
                check=False, capture_output=True
            )
            if not pod_names or pod_names.returncode != 0 or not pod_names.stdout:
                return []
            return [name for name in pod_names.stdout.split() if name]
        except Exception as e:
            print(f"❌ Failed to get pods with selector {label_selector}: {e}")
            return []

    def get_pod_events(self, pod_name, namespace):
        """Get events for a specific pod"""
        try:
            events = self.run_command(
                f"kubectl get events --field-selector involvedObject.name={pod_name} "
                f"-n {namespace} --sort-by='.lastTimestamp'",
                check=False, capture_output=True
            )
            return events.stdout if events and events.stdout else "No events found"
        except Exception as e:
            print(f"❌ Failed to get events for pod {pod_name}: {e}")
            return None

    def get_pod_logs(self, pod_name, namespace):
        """Get logs for a specific pod"""
        try:
            logs = self.run_command(
                f"kubectl logs {pod_name} -n {namespace} --tail=100",
                check=False, capture_output=True
            )
            return logs.stdout if logs and logs.stdout else "No logs available"
        except Exception as e:
            print(f"❌ Failed to get logs for pod {pod_name}: {e}")
            return None

    def is_pod_ready_for_logs(self, pod_name, namespace):
        """Check if pod is in a state where logs can be retrieved"""
        try:
            pod_status = self.run_command(
                f"kubectl get pod {pod_name} -n {namespace} "
                f"-o jsonpath='{{.status.phase}}'",
                check=False, capture_output=True
            )
            # Pods in Running, Succeeded, or Failed phases can have logs
            status_value = pod_status.stdout if pod_status and pod_status.stdout else ""
            return status_value in ["Running", "Succeeded", "Failed"]
        except Exception as e:
            print(f"❌ Failed to check pod status for {pod_name}: {e}")
            return False

    def wait_for_deployment_to_exist(self, deployment_name, namespace, timeout=300, poll_interval=10):
        """Wait for a deployment to exist with polling"""
        print(f"⏳ Waiting for {deployment_name} deployment to be created...")
        elapsed_time = 0

        while elapsed_time < timeout:
            try:
                # Check if deployment exists
                result = self.run_command(
                    f"kubectl get deployment {deployment_name} -n {namespace}",
                    check=False, capture_output=True
                )
                if result and result.returncode == 0:  # Deployment exists
                    print(f"✅ {deployment_name} deployment created successfully")
                    return True
            except Exception:
                pass

            print(f"⏳ Waiting for {deployment_name} deployment to be created... ({elapsed_time}/{timeout}s)")
            time.sleep(poll_interval)
            elapsed_time += poll_interval

        # Timeout reached
        raise Exception(f"Timeout waiting for {deployment_name} deployment to be created after {timeout}s")

    def wait_for_mlflow_ready(self, timeout=300, poll_interval=10):
        """Wait until the MLflow deployment has real serving replicas.

        Deployment condition=Available is not sufficient here because a deployment
        scaled to zero during operator-managed migration still reports Available=True.
        """
        print("⏳ Waiting for mlflow deployment to have available replicas...")
        elapsed_time = 0

        while elapsed_time < timeout:
            result = self.run_command(
                [
                    "kubectl", "get", "deployment", "mlflow",
                    "-n", self.args.namespace,
                    "-o", "jsonpath={.spec.replicas} {.status.availableReplicas}",
                ],
                check=False,
                capture_output=True,
            )
            if result.returncode != 0:
                print(
                    f"⏳ Waiting for mlflow deployment replicas... "
                    f"({elapsed_time}/{timeout}s, deployment lookup pending)"
                )
                time.sleep(poll_interval)
                elapsed_time += poll_interval
                continue

            values = result.stdout.strip().split()
            try:
                desired = int(values[0]) if len(values) > 0 and values[0] else 0
                available = int(values[1]) if len(values) > 1 and values[1] else 0
            except ValueError:
                print(
                    f"⏳ Waiting for mlflow deployment replicas... "
                    f"({elapsed_time}/{timeout}s, deployment status not parseable yet)"
                )
                time.sleep(poll_interval)
                elapsed_time += poll_interval
                continue
            if desired > 0 and available > 0:
                print(f"✅ mlflow deployment is ready with {available}/{desired} available replicas")
                return

            print(
                f"⏳ Waiting for mlflow deployment replicas... "
                f"({elapsed_time}/{timeout}s, desired={desired}, available={available})"
            )
            time.sleep(poll_interval)
            elapsed_time += poll_interval

        raise Exception(f"Timeout waiting for mlflow deployment replicas after {timeout}s")

    def debug_deployment(self, deployment_name, namespace):
        """Debug a deployment by checking pods, events, and logs"""
        print(f"🔍 Debugging deployment '{deployment_name}' in namespace '{namespace}'...")

        # Check deployment status
        try:
            print(f"📋 Deployment {deployment_name} status:")
            deployment_status = self.run_command(
                f"kubectl describe deployment {deployment_name} -n {namespace}",
                check=False, capture_output=True
            )
            if deployment_status and deployment_status.stdout:
                print(deployment_status.stdout)
            else:
                print("No deployment status available")
        except Exception as e:
            print(f"❌ Failed to get deployment status: {e}")

        # Get pods for the deployment
        pod_names = self.get_pods_for_deployment(deployment_name, namespace)

        if not pod_names:
            print(f"❌ No pods found for deployment {deployment_name}")
            return

        print(f"📋 Found {len(pod_names)} pod(s) for deployment {deployment_name}")

        # Debug each pod
        for pod_name in pod_names:
            print(f"\n🔍 Debugging pod: {pod_name}")

            # Get pod description
            try:
                pod_description = self.run_command(
                    f"kubectl describe pod {pod_name} -n {namespace}",
                    check=False, capture_output=True
                )
                if pod_description and pod_description.stdout:
                    print(f"📋 Pod description for {pod_name}:")
                    print(pod_description.stdout)
            except Exception as e:
                print(f"❌ Failed to get pod description for {pod_name}: {e}")

            # Check if pod is failing by looking at its status
            try:
                pod_status = self.run_command(
                    f"kubectl get pod {pod_name} -n {namespace} "
                    f"-o jsonpath='{{.status.phase}}'",
                    check=False, capture_output=True
                )

                status_value = pod_status.stdout if pod_status and pod_status.stdout else ""
                if status_value in ["Failed", "Pending"]:
                    print(f"⚠️  Pod {pod_name} is in {status_value} state - getting events")
                    events = self.get_pod_events(pod_name, namespace)
                    if events:
                        print(f"📋 Events for {pod_name}:")
                        print(events)
            except Exception as e:
                print(f"❌ Failed to check pod status for {pod_name}: {e}")

            # Get logs if pod is ready for logs
            if self.is_pod_ready_for_logs(pod_name, namespace):
                logs = self.get_pod_logs(pod_name, namespace)
                if logs:
                    print(f"📋 Logs for {pod_name}:")
                    print(logs)
            else:
                print(f"⚠️  Pod {pod_name} is not ready for log retrieval yet")

    def _validate_args(self):
        # Split serving requires remote metadata. Gateway routing is optional for
        # direct-Service test deployments, and artifacts may use any supported destination.
        if self.args.artifacts_server:
            invalid = []
            if self.args.backend_store != "postgres":
                invalid.append("--backend-store postgres")
            if self.args.registry_store != "postgres":
                invalid.append("--registry-store postgres")
            if self.args.artifact_storage not in ("file", "s3", "externals3"):
                invalid.append("--artifact-storage file, s3, or externals3")
            if invalid:
                raise ValueError(
                    "--artifacts-server requires " + ", ".join(invalid)
                )

        if self.args.artifact_storage == "externals3":
            missing = []
            if not self.args.s3_access_key:
                missing.append("--s3-access-key")
            if not self.args.s3_secret_key:
                missing.append("--s3-secret-key")
            if not self.args.s3_bucket:
                missing.append("--s3-bucket")
            if missing:
                raise ValueError(f"externals3 requires {', '.join(missing)} to be set")

        if self.args.ca_bundle_path and self.args.ca_bundle_configmap:
            raise ValueError("--ca-bundle-path and --ca-bundle-configmap are mutually exclusive")

        uses_postgres = (
            self.args.backend_store == "postgres"
            or self.args.registry_store == "postgres"
        )
        if uses_postgres and not self.args.skip_infrastructure:
            unsupported = []
            if self.args.postgres_user != "mlflow":
                unsupported.append("--postgres-user")
            if self.args.postgres_password != "mysecretpassword":
                unsupported.append("--postgres-password")
            if self.args.postgres_backend_db != "mydatabase":
                unsupported.append("--postgres-backend-db")
            if self.args.postgres_registry_db != "mydatabase":
                unsupported.append("--postgres-registry-db")
            if unsupported:
                raise ValueError(
                    "self-managed PostgreSQL uses fixed bootstrap settings "
                    "(user=mlflow, password=mysecretpassword, db=mydatabase); "
                    f"{', '.join(unsupported)} requires --skip-infrastructure"
                )

        if self.args.skip_infrastructure:
            tls_flags = []
            if self.args.postgres_tls:
                tls_flags.append("--postgres-tls")
            if self.args.seaweedfs_tls:
                tls_flags.append("--seaweedfs-tls")
            has_ca = self.args.ca_bundle_path or self.args.ca_bundle_configmap
            if tls_flags and not has_ca:
                raise ValueError(
                    f"--skip-infrastructure with {', '.join(tls_flags)} requires "
                    "--ca-bundle-path or --ca-bundle-configmap"
                )

    def deploy(self):
        """Main deployment orchestration"""
        self._validate_args()
        print("🚀 Starting MLflow deployment on Kubernetes cluster...")
        print(f"Configuration:")
        print(f"  Namespace: {self.args.namespace}")
        print(f"  Backend Store: {self.args.backend_store}")
        print(f"  Registry Store: {self.args.registry_store}")
        print(f"  Artifact Storage: {self.args.artifact_storage}")
        print(f"  Serve Artifacts: {self.args.serve_artifacts}")
        print(f"  Dedicated Artifacts Server: {self.args.artifacts_server}")
        if self._trace_archival_enabled():
            print(
                "  Trace Archival: enabled "
                f"(s3://{self.args.s3_bucket}/trace-archive, retention={self.args.trace_archival_retention})"
            )
        elif self.args.artifact_storage in ("s3", "externals3"):
            print("  Trace Archival: disabled (requires PostgreSQL backend and registry stores)")
        if self._garbage_collection_enabled():
            print("  Garbage Collection: enabled (PostgreSQL + S3 test configuration)")
        self._print_and_require_cluster()
        print()

        # Write all GitHub Actions outputs immediately so they're available even if
        # deployment fails (e.g. for log collection in downstream steps).
        if os.getenv('GITHUB_OUTPUT'):
            with open(os.getenv('GITHUB_OUTPUT'), 'a') as f:
                f.write(f"namespace={self.args.namespace}\n")
                if not self.args.skip_mlflow_cr:
                    f.write("mlflow_url=http://localhost:8080\n")
                f.write(f"s3_endpoint={self.args.s3_endpoint}\n")

        try:
            # Step 1: Create namespace
            self.create_namespace()

            # Step 2: Deploy dependencies based on configuration
            if self.args.backend_store == "postgres" or self.args.registry_store == "postgres":
                if not self.args.skip_infrastructure:
                    self.deploy_postgres()
                else:
                    print("⏭️  Skipping PostgreSQL deployment (--skip-infrastructure set)")
                self.create_postgres_secret()

            if self.args.artifact_storage in ("s3", "externals3"):
                self.create_s3_secret()
                if self.args.artifact_storage == "externals3":
                    print("⏭️  Skipping SeaweedFS deployment (externals3 uses caller-supplied S3)")
                elif not self.args.skip_infrastructure:
                    self.deploy_seaweedfs()
                else:
                    print("⏭️  Skipping SeaweedFS deployment (--skip-infrastructure set)")

            # Step 3: Deploy MLflow operator (skipped when operator is already installed)
            if not self.args.skip_operator:
                self.deploy_mlflow_operator()
            else:
                print("⏭️  Skipping MLflow operator deployment (--skip-operator set)")

            # Step 4: Create MLflow CR
            if not self.args.skip_mlflow_cr:
                self.deploy_mlflow()
            else:
                print("⏭️  Skipping MLflow CR creation (--skip-mlflow-cr set)")

            # Step 5: Setup port forwarding info
            if not self.args.skip_mlflow_cr:
                self.setup_port_forward()

            print("✅ MLflow deployment completed successfully!")

        except Exception as e:
            print(f"❌ Deployment failed: {e}")
            sys.exit(1)
        finally:
            # Remove generated private key from working tree regardless of outcome.
            kind_overlay = self.ci_test_infra_path("overlays", "kind")
            for fname in ("tls.crt", "tls.key"):
                fpath = kind_overlay / fname
                if fpath.exists():
                    fpath.unlink()
            # Clean up the CA temp directory (contains CA private key).
            if self._ca_tmpdir:
                self._ca_tmpdir.cleanup()
                self._ca_tmpdir = None
                print("🗑️  Removed CA temp directory")


def main():
    parser = argparse.ArgumentParser(description="Deploy MLflow on Kubernetes cluster")
    parser.add_argument("--cleanup-tls", action="store_true", default=False,
                        help="Remove TLS resources created by a prior deployment and exit. "
                             "Only --namespace, --postgres-tls, and --seaweedfs-tls are "
                             "used; all other arguments are ignored. Resources from "
                             "--ca-bundle-configmap are externally managed and not cleaned up.")

    # Basic configuration
    parser.add_argument("--namespace", default="mlflow",
                       help="Kubernetes namespace")
    parser.add_argument("--mlflow-image", required=False,
                       help="Full MLflow image name and tag")
    parser.add_argument("--use-operator-mlflow-image", action="store_true", default=False,
                       help="Omit the MLflow custom resource image override")
    parser.add_argument("--mlflow-operator-image", default="quay.io/opendatahub/mlflow-operator:odh-stable",
                       help="Full MLflow operator image name and tag")
    parser.add_argument("--mlflow-url", default="",
                       help="External MLflow base URL configured on a newly deployed operator")
    parser.add_argument("--skip-operator", action="store_true", default=False,
                       help="Skip deploying the MLflow operator (assume it is already installed)")
    parser.add_argument("--skip-mlflow-cr", action="store_true", default=False,
                       help="Skip creating the MLflow custom resource (provision infra/operator only)")
    parser.add_argument("--skip-infrastructure", action="store_true", default=False,
                       help="Skip deploying PostgreSQL and SeaweedFS (assume they are pre-existing); "
                            "credentials secrets are still created")

    # Storage configuration
    parser.add_argument("--backend-store", choices=["sqlite", "postgres"],
                       default="sqlite", help="Backend store type")
    parser.add_argument("--registry-store", choices=["sqlite", "postgres"],
                       default="sqlite", help="Registry store type")
    parser.add_argument("--artifact-storage", choices=["file", "s3", "externals3"],
                       default="file",
                       help="Artifact storage type: 'file' (local), 's3' (in-cluster SeaweedFS), "
                            "'externals3' (external S3 via caller-supplied AWS_* credentials, no SeaweedFS deployed)")
    parser.add_argument("--serve-artifacts", choices=["true", "false"],
                       default="true", help="Whether to serve artifacts")
    parser.add_argument("--artifacts-server", action="store_true", default=False,
                       help="Enable the dedicated metadata-aware artifact server")

    # Custom URIs
    parser.add_argument("--backend-store-uri", default="sqlite:////mlflow/mlflow.db")
    parser.add_argument("--registry-store-uri", default="sqlite:////mlflow/mlflow.db")
    parser.add_argument("--artifacts-destination", default="file:///mlflow/artifacts")

    # TLS flags — enable self-signed TLS for self-deployed infrastructure.
    # Postgres and SeaweedFS certs are generated on the host by this script
    # via openssl and stored as Secrets before the Deployments are applied.
    parser.add_argument("--postgres-tls", action="store_true", default=False,
                       help="Enable TLS on the self-deployed PostgreSQL server.")
    parser.add_argument("--seaweedfs-tls", action="store_true", default=False,
                       help="Enable TLS on the self-deployed SeaweedFS S3 endpoint.")

    # External CA bundle — use when connecting to pre-existing TLS-enabled storage
    # (i.e. --skip-infrastructure + --postgres-tls / --seaweedfs-tls).
    parser.add_argument("--ca-bundle-path", default="",
                       help="Path to a PEM CA bundle file. deploy.py creates a ConfigMap from it. "
                            "Mutually exclusive with --ca-bundle-configmap.")
    parser.add_argument("--ca-bundle-configmap", default="",
                       help="Name of an existing ConfigMap containing the CA bundle. "
                            "Mutually exclusive with --ca-bundle-path.")

    # Target platform — selects the appropriate kustomize overlay for infrastructure
    parser.add_argument("--platform", default="base", choices=["base", "openshift"],
                       help="Target platform (default: base). Selects the postgres/seaweedfs "
                            "overlay: 'base' uses the platform-agnostic overlay, "
                            "'openshift' uses the OpenShift overlay with platform-specific patches.")

    # Infrastructure images (override to avoid Docker Hub rate limits).
    # The OpenShift overlay patches in RHEL POSTGRESQL_* env vars and
    # /var/lib/pgsql paths; those only work with registry.redhat.io/rhel9/postgresql-*.
    parser.add_argument("--postgres-image", default=None,
                       help="PostgreSQL container image. Default: postgres:13 on base, "
                            "registry.redhat.io/rhel9/postgresql-13:latest on OpenShift")
    parser.add_argument("--seaweedfs-image", default=None,
                       help="SeaweedFS container image. Default: docker.io/chrislusf/seaweedfs:4.07 on "
                            "base, ghcr.io/chrislusf/seaweedfs:4.07 on OpenShift (avoids Docker Hub "
                            "short-name mode and unauthenticated rate limits)")

    # PostgreSQL configuration
    parser.add_argument("--postgres-sslmode", default=None,
                       help="PostgreSQL sslmode appended to the connection URI "
                            "(e.g. disable, require, verify-full). "
                            "Default: 'verify-full' when --postgres-tls is set, 'disable' otherwise.")
    parser.add_argument("--postgres-host", default="")
    parser.add_argument("--postgres-port", default="5432")
    parser.add_argument("--postgres-user", default="mlflow")
    parser.add_argument("--postgres-password", default="mysecretpassword")
    parser.add_argument("--postgres-backend-db", default="mydatabase")
    parser.add_argument("--postgres-registry-db", default="mydatabase")

    # S3 configuration
    parser.add_argument("--s3-bucket", default="")
    parser.add_argument("--s3-access-key", default="")
    parser.add_argument("--s3-secret-key", default="")
    parser.add_argument("--s3-endpoint", default="",
                       help="S3 endpoint URL override (e.g. for MinIO/SeaweedFS). "
                            "Omit for real AWS when using --artifact-storage externals3.")
    parser.add_argument("--s3-region", default="",
                       help="AWS region (optional; used when --artifact-storage externals3)")
    parser.add_argument("--trace-archival-retention", default="30d",
                       help="Retention passed to spec.traceArchival when artifact storage is s3 or externals3 "
                            "and both metadata stores use PostgreSQL (default: 30d).")
    parser.add_argument("--trace-rollups-smoke", action="store_true",
                       help="Use a non-firing CronJob schedule for the PostgreSQL rollup smoke test.")
    parser.add_argument("--workspace-label-selector", default="")

    args = parser.parse_args()

    if args.postgres_image is None:
        if args.platform == "openshift":
            args.postgres_image = "registry.redhat.io/rhel9/postgresql-13:latest"
        else:
            args.postgres_image = "postgres:13"

    if args.seaweedfs_image is None:
        if args.platform == "openshift":
            # GHCR is the upstream publish target and avoids Docker Hub rate limits.
            args.seaweedfs_image = "ghcr.io/chrislusf/seaweedfs:4.07"
        else:
            args.seaweedfs_image = "docker.io/chrislusf/seaweedfs:4.07"

    # OpenShift cri-o short-name mode rejects docker.io short names such as
    # chrislusf/seaweedfs:4.07 (ImageInspectError / ambiguous list).
    if args.platform == "openshift" and "/" in args.seaweedfs_image:
        registry = args.seaweedfs_image.split("/", 1)[0]
        if "." not in registry and ":" not in registry and registry != "localhost":
            args.seaweedfs_image = f"docker.io/{args.seaweedfs_image}"

    # Apply SeaweedFS defaults for self-deployed S3 storage if not provided
    if args.artifact_storage == "s3":
        args.s3_bucket = args.s3_bucket or "mlpipeline"
        args.s3_access_key = args.s3_access_key or "minio"
        args.s3_secret_key = args.s3_secret_key or "minio123"

    deployer = MLflowDeployer(args)
    if args.cleanup_tls:
        deployer.cleanup_tls_certificates()
    else:
        deployer.deploy()


if __name__ == "__main__":
    main()
