"""Observe a rollup-capable MLflow upgrade between its pytest phases."""

import argparse
import json

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from packaging.version import Version

from mlflow_tests.utils.wait import wait_until

from ..actions.job_utils import JOB_API_REQUEST_TIMEOUT_SECONDS
from ..actions.trace_rollups_actions import MLFLOW_API_GROUP, MLFLOW_API_PLURAL, MLFLOW_API_VERSION
from .rollup_upgrade import SUSPENDED_ROLLUP_CRONJOB_UID_ANNOTATION, owned_by_mlflow
from .trace_rollups import (
    ISOLATED_ROLLUP_TIMING,
    MIGRATION_OBSERVATION_KEY,
    _read_rollup_cronjob,
    _rollup_schedule,
    read_rollup_handoff,
)
from .utils import KUBERNETES_TRANSIENT_RETRY_RULES, normalize_mlflow_version

MIGRATION_JOB_SELECTOR = (
    "mlflow.opendatahub.io/migration-job=true,mlflow.opendatahub.io/migration-instance=mlflow"
)


def _job_result(job):
    if job.status is None:
        return None
    # Match the operator, which can start rollout before the Job's Complete condition.
    if job.status.succeeded:
        return "Succeeded"
    if any(condition.type == "Failed" and condition.status == "True" for condition in job.status.conditions or []):
        return "Failed"
    return None


def observe_migration(batch, namespace, mlflow_uid, cronjob_uid, timeout):
    def read_cronjob():
        cronjob = _read_rollup_cronjob(batch, namespace)
        if cronjob.metadata.uid != cronjob_uid or not owned_by_mlflow(cronjob, mlflow_uid):
            raise RuntimeError("The original MLflow-owned rollup CronJob was replaced or lost ownership")
        if _rollup_schedule(cronjob) != (
            ISOLATED_ROLLUP_TIMING["schedule"], ISOLATED_ROLLUP_TIMING["timeZone"]
        ):
            raise RuntimeError("The rollup CronJob lost its isolated test schedule")
        return cronjob

    def list_migrations():
        jobs = batch.list_namespaced_job(
            namespace,
            label_selector=MIGRATION_JOB_SELECTOR,
            _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
        ).items
        return {job.metadata.uid: job for job in jobs if owned_by_mlflow(job, mlflow_uid)}

    if read_cronjob().spec.suspend:
        raise RuntimeError("The rollup CronJob must be unsuspended before the upgrade")
    baseline = list_migrations()
    if any(_job_result(job) is None for job in baseline.values()):
        raise RuntimeError("An MLflow migration Job is already in progress")

    print("Ready to monitor. Start the MLflow upgrade now.", flush=True)
    suspended_during = set()

    @wait_until(
        description="migration completion and rollup scheduling resumption",
        timeout=timeout,
        retry_rules=KUBERNETES_TRANSIENT_RETRY_RULES,
        progress_interval=15,
    )
    def observe():
        jobs = {uid: job for uid, job in list_migrations().items() if uid not in baseline}
        cronjob = read_cronjob()
        pending = {uid for uid, job in jobs.items() if _job_result(job) is None}
        if pending:
            # Read the Jobs on both sides of the CronJob sample so a migration
            # finishing mid-sample cannot establish that suspension overlapped it.
            confirmed = {uid: job for uid, job in list_migrations().items() if uid in pending}
            for uid, job in confirmed.items():
                if _job_result(job) is not None:
                    continue
                if not cronjob.spec.suspend:
                    raise RuntimeError(f"Rollup scheduling was enabled during migration Job {job.metadata.name}")
                previous = jobs[uid].status
                if previous and previous.active and job.status and job.status.active:
                    suspended_during.add(uid)
            return None
        for uid, job in jobs.items():
            if _job_result(job) != "Succeeded":
                continue
            annotations = job.metadata.annotations or {}
            suspended_cronjob_uid = annotations.get(SUSPENDED_ROLLUP_CRONJOB_UID_ANNOTATION)
            if suspended_cronjob_uid is not None and suspended_cronjob_uid != cronjob_uid:
                raise RuntimeError(
                    f"Migration Job {job.metadata.name} recorded suspension of a different rollup CronJob"
                )
            # Older operators do not record suspension on the migration Job.
            if suspended_cronjob_uid is None and uid not in suspended_during:
                raise RuntimeError(f"Did not observe rollup suspension while migration Job {job.metadata.name} was active")
            if not cronjob.spec.suspend:
                return {"cronjob_uid": cronjob_uid, "migration_job": job.metadata.name, "migration_job_uid": uid}
        return None

    return observe()


def _publish_observation(core, workspace, handoff, dataset, observation):
    @wait_until(
        description="publishing rollup migration evidence",
        timeout=30,
        retry_rules={
            **KUBERNETES_TRANSIENT_RETRY_RULES,
            ApiException: lambda error: (
                error.status == 409 or KUBERNETES_TRANSIENT_RETRY_RULES[ApiException](error)
            ),
        },
    )
    def publish() -> bool:
        published = read_rollup_handoff(core, workspace)
        if published is None:
            raise RuntimeError("The rollup upgrade handoff disappeared during observation")
        current, current_dataset = published
        if current.metadata.uid != handoff.metadata.uid or current_dataset != dataset:
            raise RuntimeError("The rollup upgrade handoff changed during observation")

        evidence = current.data.get(MIGRATION_OBSERVATION_KEY)
        if evidence:
            if json.loads(evidence) == observation:
                return True
            raise RuntimeError("The rollup upgrade handoff already contains different migration evidence")

        core.patch_namespaced_config_map(
            current.metadata.name, workspace,
            {
                "metadata": {"resourceVersion": current.metadata.resource_version},
                "data": {MIGRATION_OBSERVATION_KEY: json.dumps(observation)},
            },
            _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
        )
        return True

    publish()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True, help="namespace of the MLflow workloads")
    parser.add_argument("--workspace", default="mlflow-upgrade-test-workspace", help="pre-upgrade pytest workspace")
    parser.add_argument("--timeout", type=int, default=1800, help="maximum seconds to observe the upgrade")
    args = parser.parse_args()
    config.load_kube_config()
    core = client.CoreV1Api()
    published = read_rollup_handoff(core, args.workspace)
    if published is None:
        parser.error("no trace-rollup dataset was published for this upgrade")
    handoff, dataset = published
    if Version(normalize_mlflow_version(dataset["source_version"])) < Version("3.17"):
        parser.error("the observer requires an MLflow 3.17 or newer source")
    if handoff.data.get(MIGRATION_OBSERVATION_KEY):
        parser.error("this pre-upgrade dataset already has migration evidence")
    mlflow = client.CustomObjectsApi().get_cluster_custom_object(
        MLFLOW_API_GROUP, MLFLOW_API_VERSION, MLFLOW_API_PLURAL, "mlflow",
        _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
    )
    observation = observe_migration(
        client.BatchV1Api(), args.namespace, mlflow["metadata"]["uid"],
        dataset["schedule_isolation"]["cronjob_uid"], args.timeout,
    )
    _publish_observation(core, args.workspace, handoff, dataset, observation)
    print(f"Observed rollup suspension and resumption across Job {observation['migration_job']}.")


if __name__ == "__main__":
    main()
