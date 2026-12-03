"""PostgreSQL trace-rollup datasets shared by the two upgrade phases."""

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import pytest
import requests
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from mlflow.utils.workspace_utils import WORKSPACE_HEADER_NAME
from packaging.version import Version
from psycopg2.extras import RealDictCursor

from mlflow_tests.utils.wait import wait_until

from ..actions.job_utils import JOB_API_REQUEST_TIMEOUT_SECONDS, wait_for_job_complete
from ..actions.trace_rollups_actions import (
    MLFLOW_API_GROUP,
    MLFLOW_API_PLURAL,
    MLFLOW_API_VERSION,
    ROLLUPS_TEST_SCHEDULE,
    ROLLUPS_TEST_TIME_ZONE,
    ROLLUP_TABLE,
    action_cleanup_trace_rollups,
    action_query_trace_rollup_metrics,
    action_read_trace_rollup_rows,
    action_run_trace_rollup_job,
    action_seed_trace_rollup_traces,
    expected_rollup_values,
    prepare_rollup_backend,
    prepare_rollup_cronjob,
)
from ..constants.config import Config
from ..http_utils import get_mlflow_base_uri, get_requests_verify_value
from ..shared import TestContext
from ..validations.trace_rollups_validations import (
    validate_trace_rollup_api_metrics,
    validate_trace_rollup_rows,
    validate_trace_rollup_traces_seeded,
)
from .actions import action_ensure_upgrade_experiment, action_write_pre_upgrade_version_configmap
from .rollup_upgrade import (
    DEFAULT_SCHEDULE,
    JOB_LABEL,
    SCHEDULED_TIMESTAMP,
    check_aging,
    check_maintenance,
    mlflow_upgrade_state,
    seed_baseline,
    verify_baseline,
    verify_initial_rollups,
)
from .utils import get_pre_upgrade_version_from_configmap, normalize_mlflow_version

HANDOFF_NAME = "mlflow-upgrade-trace-rollups"
MAINTENANCE_HANDOFF_NAME = "mlflow-trace-rollup-maintenance"
RHOAI_SOURCE_REVISION = "a8b9c0d1e2f3"
RHOAI_TARGET_REVISION = "e7d1f4b2a9c6"
RHOAI_ROLLUP_TABLES = (
    ROLLUP_TABLE,
    "sql_span_cost_daily_rollups",
    "sql_assessment_daily_rollups",
)
requires_postgres = pytest.mark.skipif(
    not Config.UPGRADE_TRACE_ROLLUPS_ENABLED,
    reason="upgrade rollup checks require harness PostgreSQL",
)
requires_openshift_upgrade = pytest.mark.skipif(
    not Config.OPENSHIFT_TRACE_ROLLUP_UPGRADE,
    reason="OpenShift trace-rollup upgrade validation is opt-in",
)


def _select_source(version: str, *, source_gate: str) -> None:
    source = Version(normalize_mlflow_version(version))
    gate = Version(source_gate)
    applies = source >= gate if source_gate == "3.17" else source == gate
    if not applies:
        pytest.skip(f"Rollup scenario does not apply to MLflow source {source}")


def _runtime_version(workspace: str) -> str:
    response = requests.get(
        f"{get_mlflow_base_uri()}/version",
        headers={
            "Authorization": f"Bearer {Config.K8_API_TOKEN}",
            WORKSPACE_HEADER_NAME: workspace,
        },
        verify=get_requests_verify_value(),
        timeout=Config.REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.text.strip()


@contextmanager
def _backend(test_context: TestContext):
    try:
        yield prepare_rollup_backend(test_context)
    finally:
        action_cleanup_trace_rollups(test_context, preserve_dataset=True)


def _table_exists(connection) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (ROLLUP_TABLE,))
        return cursor.fetchone()[0]


def _verify_operator_defaults(spec: dict) -> None:
    image_config = spec.get("image") or {}
    assert image_config.get("image") is None, "Expected the operator-supplied MLflow image"
    assert "traceRollups" not in spec, "Expected default trace rollup settings"


def _verify_rhoai_schema(connection, *, target: bool) -> None:
    expected_revision = RHOAI_TARGET_REVISION if target else RHOAI_SOURCE_REVISION
    with connection.cursor() as cursor:
        cursor.execute("SELECT version_num FROM alembic_version")
        revisions = [row[0] for row in cursor.fetchall()]
        assert revisions == [expected_revision], (
            f"Expected Alembic {expected_revision}, observed {revisions}"
        )
        for table in RHOAI_ROLLUP_TABLES:
            cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (table,))
            assert cursor.fetchone()[0] == target, (
                f"Unexpected presence of {table} at {expected_revision}"
            )


def _set_rollup_schedule(trace_rollups: dict | None) -> None:
    client.CustomObjectsApi().patch_cluster_custom_object(
        MLFLOW_API_GROUP,
        MLFLOW_API_VERSION,
        MLFLOW_API_PLURAL,
        "mlflow",
        {"spec": {"traceRollups": trace_rollups}},
        _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
    )


def _await_scheduled_rollup(state: dict) -> str:
    """Use the first CronJob run after availability, scheduling one if needed."""
    batch = state["batch_api"]
    namespace = state["namespace"]
    cronjob = state["cronjob"]
    available_at = datetime.fromisoformat(state["mlflow_available_at"])

    def first_scheduled_job() -> str | None:
        jobs = batch.list_namespaced_job(
            namespace,
            label_selector=JOB_LABEL,
            _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
        )
        matches = []
        for job in jobs.items:
            timestamp = (job.metadata.annotations or {}).get(SCHEDULED_TIMESTAMP)
            if timestamp and any(
                owner.kind == "CronJob" and owner.uid == cronjob.metadata.uid and owner.controller
                for owner in job.metadata.owner_references or []
            ):
                scheduled_at = datetime.fromisoformat(timestamp)
                if scheduled_at >= available_at:
                    matches.append((scheduled_at, job.metadata.name))
        return min(matches)[1] if matches else None

    name = first_scheduled_job()
    schedule_changed = name is None
    try:
        if schedule_changed:
            current_minute = datetime.now(timezone.utc).replace(second=0, microsecond=0)
            scheduled_at = current_minute + timedelta(minutes=2)
            schedule = f"{scheduled_at.minute} {scheduled_at.hour} * * *"
            _set_rollup_schedule({"schedule": schedule, "timeZone": ROLLUPS_TEST_TIME_ZONE})
            name = wait_until(
                description=f"{cronjob.metadata.name} to create a scheduled Job after MLflow became available",
                timeout=240,
                interval=2,
                until=lambda name: name is not None,
            )(first_scheduled_job)()
        wait_for_job_complete(
            batch, state["core_api"], name, namespace, job_description="Scheduled SQL trace rollup"
        )
        return name
    finally:
        if schedule_changed:
            _set_rollup_schedule(None)


def _snapshot(connection, experiment_id: str) -> list[dict]:
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            """
            SELECT rollup_day::text AS day, metric_name, grouping_set, trace_status,
                   sample_count, sum_value, min_value, max_value, p50_value, p90_value, p99_value
              FROM sql_trace_metric_daily_rollups
             WHERE experiment_id = %s
             ORDER BY rollup_day, metric_name, grouping_set, trace_status, id
            """,
            (int(experiment_id),),
        )
        return cursor.fetchall()


@contextmanager
def _isolated_rollup_schedule(
    state: dict, *, original_settings: dict | None = None,
) -> Iterator[None]:
    """Keep scheduled Jobs out of the one-off materialization check."""
    batch = state["batch_api"]
    namespace = state["namespace"]
    cronjob = state["cronjob"]
    original_schedule = (cronjob.spec.schedule, cronjob.spec.time_zone)

    def owned_jobs():
        return [
            job
            for job in batch.list_namespaced_job(
                namespace,
            label_selector=JOB_LABEL,
                _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
            ).items
            if any(ref.uid == cronjob.metadata.uid for ref in job.metadata.owner_references or [])
        ]

    def live_schedule() -> tuple[str, str | None]:
        live = batch.read_namespaced_cron_job(
            cronjob.metadata.name, namespace, _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS
        )
        assert live.metadata.uid == cronjob.metadata.uid, "Rollup CronJob was replaced"
        return live.spec.schedule, live.spec.time_zone

    @wait_until(
        description="isolated rollup schedule and finished Jobs",
        timeout=180,
        interval=2,
        until=lambda uids: uids is not None,
    )
    def finished_jobs() -> set[str] | None:
        if live_schedule() != (ROLLUPS_TEST_SCHEDULE, ROLLUPS_TEST_TIME_ZONE):
            return None
        jobs = owned_jobs()
        for job in jobs:
            if not job.status or not any(
                condition.status == "True" and condition.type in {"Complete", "Failed"}
                for condition in job.status.conditions or []
            ):
                return None
        return {job.metadata.uid for job in jobs}

    _set_rollup_schedule({"schedule": ROLLUPS_TEST_SCHEDULE, "timeZone": ROLLUPS_TEST_TIME_ZONE})
    try:
        existing_uids = finished_jobs()
        prepare_rollup_cronjob(state)
        yield
        # A CronJob controller pass already in flight could still create a Job.
        unexpected = [
            job.metadata.name
            for job in owned_jobs()
            if job.metadata.uid not in existing_uids
            and job.metadata.name not in state["test_created_job_names"]
        ]
        assert not unexpected, f"Scheduled rollup Jobs ran during the one-off check: {unexpected}"
    finally:
        restore = None
        if original_settings is not None:
            restore = {key: original_settings.get(key) for key in ("schedule", "timeZone")}
        _set_rollup_schedule(restore)
        wait_until(description="restored rollup schedule", timeout=180, interval=2)(
            lambda: live_schedule() == original_schedule
        )()


def seed_rollups(test_context: TestContext, *, source_gate: str) -> None:
    workspace = test_context.active_workspace
    runtime_version = _runtime_version(workspace)
    _select_source(runtime_version, source_gate=source_gate)
    source = normalize_mlflow_version(runtime_version)
    rhoai_upgrade = source_gate == "3.14"
    if rhoai_upgrade:
        assert Version(runtime_version).public == "3.14.0", (
            f"Expected MLflow 3.14.0, got {runtime_version}"
        )
    with _backend(test_context) as spec:
        state = test_context.trace_rollups_state
        connection = state["database_connection"]
        if rhoai_upgrade:
            _verify_operator_defaults(spec)
            _verify_rhoai_schema(connection, target=False)
            identity = mlflow_upgrade_state(client.CustomObjectsApi())
            dataset = seed_baseline(test_context, identity)
            _write_handoff(test_context, {"source_version": source, **dataset})
            return
        prepare_rollup_cronjob(state)
        test_context.upgrade_state["current_experiment"] = {"experiment_name": HANDOFF_NAME}
        action_ensure_upgrade_experiment(test_context)
        action_seed_trace_rollup_traces(test_context)
        validate_trace_rollup_traces_seeded(test_context)
        dataset = {
            "source_version": source,
            "experiment_id": test_context.active_experiment_id,
            "start_time_ms": state["start_time_ms"],
            "end_time_ms": state["end_time_ms"],
            "latencies_by_day": {
                day.isoformat(): values for day, values in state["trace_latencies_by_day"].items()
            },
        }
        action_run_trace_rollup_job(test_context)
        action_read_trace_rollup_rows(test_context)
        validate_trace_rollup_rows(test_context)
        dataset["rows"] = _snapshot(connection, test_context.active_experiment_id)
        assert dataset["rows"], "No materialized trace metric rows to preserve"
        _write_handoff(test_context, dataset)


def _write_handoff(test_context: TestContext, dataset: dict) -> None:
    test_context.trace_rollups_state["core_api"].create_namespaced_config_map(
        test_context.active_workspace,
        client.V1ConfigMap(
            metadata=client.V1ObjectMeta(name=HANDOFF_NAME),
            data={"dataset": json.dumps(dataset)},
        ),
    )
    # Also support running just the rollup pair with pytest -k.
    action_write_pre_upgrade_version_configmap(test_context)


def verify_rollups(test_context: TestContext, *, source_gate: str) -> None:
    selected = get_pre_upgrade_version_from_configmap()
    _select_source(selected, source_gate=source_gate)
    workspace = test_context.active_workspace
    configmap = client.CoreV1Api().read_namespaced_config_map(HANDOFF_NAME, workspace)
    dataset = json.loads(configmap.data["dataset"])
    dataset_source = normalize_mlflow_version(dataset["source_version"])
    assert dataset_source == selected, (
        f"Rollup dataset source {dataset_source} does not match recorded source {selected}"
    )
    if source_gate == "3.14":
        _verify_rhoai_upgrade(test_context, dataset)
        return
    experiment_id = dataset["experiment_id"]
    experiment = test_context.user_client.get_experiment_by_name(HANDOFF_NAME)
    assert experiment is not None and experiment.experiment_id == experiment_id

    with _backend(test_context):
        state = test_context.trace_rollups_state
        connection = state["database_connection"]
        test_context.active_experiment_id = experiment_id
        state.update(
            workspace=workspace,
            start_time_ms=dataset["start_time_ms"],
            end_time_ms=dataset["end_time_ms"],
            trace_latencies_by_day={
                date.fromisoformat(day): values
                for day, values in dataset["latencies_by_day"].items()
            },
        )
        prepare_rollup_cronjob(state)
        assert _table_exists(connection), "Migration did not create the rollup schema"
        # Read before any Job can reconstruct rows lost during migration.
        assert _snapshot(connection, experiment_id) == dataset["rows"], (
            f"Trace rollup rows changed across migration for experiment {experiment_id}"
        )
        _validate_rollup_results(test_context)


def _verify_rhoai_upgrade(test_context: TestContext, dataset: dict) -> None:
    if os.environ.get("OPENSHIFT_TRACE_ROLLUP_AGING") == "true":
        pytest.skip("Natural aging is checked by the rollup maintenance test")
    workspace = test_context.active_workspace
    target = _runtime_version(workspace)
    assert Version(target).public == "3.17.0", f"Expected MLflow 3.17.0, got {target}"
    with _backend(test_context) as spec:
        state = test_context.trace_rollups_state
        connection = state["database_connection"]
        _verify_operator_defaults(spec)
        target_identity = mlflow_upgrade_state(client.CustomObjectsApi(), dataset["platform"]["mlflow_uid"])
        state["mlflow_available_at"] = target_identity["available_at"]
        _verify_rhoai_schema(connection, target=True)
        cronjob = prepare_rollup_cronjob(state)
        assert (cronjob.spec.schedule, cronjob.spec.time_zone) == DEFAULT_SCHEDULE
        verify_baseline(test_context, dataset)
        name = _await_scheduled_rollup(state)
        with _isolated_rollup_schedule(state):
            verify_initial_rollups(test_context, dataset, name)


def _read_handoff_data(core: client.CoreV1Api, name: str, workspace: str) -> dict:
    try:
        return core.read_namespaced_config_map(name, workspace).data or {}
    except ApiException as exc:
        if exc.status != 404:
            raise
        return {}


def verify_rollup_maintenance(test_context: TestContext) -> None:
    workspace = test_context.active_workspace
    version = _runtime_version(workspace)
    if Version(normalize_mlflow_version(version)) < Version("3.17"):
        pytest.skip(f"Rollup maintenance requires MLflow 3.17 or newer, got {version}")

    with _backend(test_context) as spec:
        state = test_context.trace_rollups_state
        core = state["core_api"]
        prepare_rollup_cronjob(state)
        if os.environ.get("OPENSHIFT_TRACE_ROLLUP_AGING") == "true":
            maintenance_data = _read_handoff_data(core, MAINTENANCE_HANDOFF_NAME, workspace)
            aging = maintenance_data.get("maintenance")
            assert aging is not None, "Run the rollup maintenance test before natural aging"
            check_aging(test_context, json.loads(aging))
            return

        upgrade_data = _read_handoff_data(core, HANDOFF_NAME, workspace)
        dataset = json.loads(upgrade_data.get("dataset", "{}"))
        if dataset.get("source_version") == "3.14":
            # Give the scheduler the first pass over any seeded 3.14 data.
            _verify_operator_defaults(spec)
            identity = mlflow_upgrade_state(client.CustomObjectsApi(), dataset["platform"]["mlflow_uid"])
            state["mlflow_available_at"] = identity["available_at"]
            _await_scheduled_rollup(state)
        with _isolated_rollup_schedule(state, original_settings=spec.get("traceRollups")):
            aging = check_maintenance(test_context)
        data = {"maintenance": json.dumps(aging)}
        configmap = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(name=MAINTENANCE_HANDOFF_NAME), data=data,
        )
        try:
            core.create_namespaced_config_map(workspace, configmap)
        except ApiException as exc:
            if exc.status != 409:
                raise
            core.patch_namespaced_config_map(MAINTENANCE_HANDOFF_NAME, workspace, {"data": data})


def _validate_rollup_results(test_context: TestContext) -> None:
    state = test_context.trace_rollups_state
    action_read_trace_rollup_rows(test_context)
    validate_trace_rollup_rows(test_context)
    state["expected"] = expected_rollup_values(
        [latency for values in state["trace_latencies_by_day"].values() for latency in values]
    )
    state["expected_rollup_passes"].append(state["expected"])
    action_query_trace_rollup_metrics(test_context)
    validate_trace_rollup_api_metrics(test_context)
