"""PostgreSQL trace-rollup datasets shared by the two upgrade phases."""

import json
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timedelta, timezone

import pytest
import requests
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from mlflow.utils.workspace_utils import WORKSPACE_HEADER_NAME
from packaging.version import Version
from psycopg2.extras import RealDictCursor

from mlflow_tests.utils.wait import retry, wait_until

from ..actions.job_utils import JOB_API_REQUEST_TIMEOUT_SECONDS, wait_for_job_complete
from ..actions.trace_rollups_actions import (
    MLFLOW_API_GROUP,
    MLFLOW_API_PLURAL,
    MLFLOW_API_VERSION,
    ROLLUPS_CRONJOB_NAME,
    ROLLUPS_TEST_SCHEDULE,
    ROLLUPS_TEST_TIME_ZONE,
    ROLLUP_TABLE,
    _mlflow_cr,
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
from .actions import action_ensure_upgrade_experiment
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
    verify_migration_rollup_suspension,
)
from .utils import (
    KUBERNETES_TRANSIENT_RETRY_RULES,
    get_pre_upgrade_version_from_configmap,
    normalize_mlflow_version,
    upsert_pre_upgrade_version_configmap,
)

ROLLUP_EXPERIMENT_NAME = "mlflow-upgrade-trace-rollups"
LEGACY_HANDOFF_NAME = "mlflow-upgrade-trace-rollups"
ROLLUP_DATASET_KEY = "dataset"
MIGRATION_OBSERVATION_KEY = "migration_observation"
MAINTENANCE_HANDOFF_NAME = "mlflow-trace-rollup-maintenance"
ISOLATED_ROLLUP_TIMING = {"schedule": ROLLUPS_TEST_SCHEDULE, "timeZone": ROLLUPS_TEST_TIME_ZONE}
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


def _set_rollup_schedule(trace_rollups: dict | None, *, resource_version: str | None = None) -> None:
    patch = {"spec": {"traceRollups": trace_rollups}}
    if resource_version is not None:
        patch["metadata"] = {"resourceVersion": resource_version}
    client.CustomObjectsApi().patch_cluster_custom_object(
        MLFLOW_API_GROUP,
        MLFLOW_API_VERSION,
        MLFLOW_API_PLURAL,
        "mlflow",
        patch,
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

            @wait_until(
                description=f"{cronjob.metadata.name} to restore schedule {DEFAULT_SCHEDULE}",
                timeout=180,
                interval=2,
                until=lambda timing: timing == DEFAULT_SCHEDULE,
                retry_rules=KUBERNETES_TRANSIENT_RETRY_RULES,
            )
            def read_restored_schedule() -> tuple[str, str | None]:
                live = _read_rollup_cronjob(batch, namespace)
                assert live.metadata.uid == cronjob.metadata.uid, (
                    "Rollup CronJob was replaced while restoring the default schedule"
                )
                return _rollup_schedule(live)

            read_restored_schedule()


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


def _read_rollup_cronjob(batch, namespace: str) -> client.V1CronJob:
    return batch.read_namespaced_cron_job(
        ROLLUPS_CRONJOB_NAME, namespace, _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS
    )


def _rollup_schedule(cronjob: client.V1CronJob) -> tuple[str, str | None]:
    return cronjob.spec.schedule, cronjob.spec.time_zone


def _owned_rollup_jobs(state: dict, cronjob_uid: str) -> list[client.V1Job]:
    jobs = state["batch_api"].list_namespaced_job(
        state["namespace"], _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS
    )
    return [
        job for job in jobs.items
        if any(ref.uid == cronjob_uid for ref in job.metadata.owner_references or [])
    ]


def _last_rollup_schedule_time(cronjob: client.V1CronJob) -> str | None:
    timestamp = cronjob.status.last_schedule_time if cronjob.status else None
    return timestamp.isoformat() if timestamp else None


def _verify_rollup_schedule_isolation(state: dict, checkpoint: dict) -> None:
    cronjob_uid = checkpoint["cronjob_uid"]
    live = _read_rollup_cronjob(state["batch_api"], state["namespace"])
    assert live.metadata.uid == cronjob_uid, "Rollup CronJob was replaced during isolation"
    assert _rollup_schedule(live) == (ROLLUPS_TEST_SCHEDULE, ROLLUPS_TEST_TIME_ZONE), (
        "Rollup CronJob lost its test schedule during isolation"
    )
    # CronJob status can reveal scheduled runs whose Jobs were already pruned.
    assert _last_rollup_schedule_time(live) == checkpoint["last_schedule_time"], (
        "Rollup CronJob scheduled a Job during isolation"
    )
    unexpected = [
        job.metadata.name for job in _owned_rollup_jobs(state, cronjob_uid)
        if job.metadata.uid not in checkpoint["job_uids"]
        and job.metadata.name not in state["test_created_job_names"]
    ]
    assert not unexpected, f"Unexpected rollup Jobs during isolation: {unexpected}"


def _restore_rollup_schedule(batch, namespace: str, checkpoint: dict) -> None:
    restore_timing = checkpoint["restore_timing"]
    original_timing = {key: (restore_timing or {}).get(key) for key in ISOLATED_ROLLUP_TIMING}

    @wait_until(
        description="restoring the MLflow rollup schedule settings",
        timeout=30,
        retry_rules={ApiException: lambda exc: exc.status == 409},
    )
    def restore_settings() -> bool:
        resource = _mlflow_cr(client.CustomObjectsApi())
        current_settings = resource["spec"].get("traceRollups") or {}
        current_timing = {key: current_settings.get(key) for key in ISOLATED_ROLLUP_TIMING}
        if current_timing == original_timing:
            return True
        if current_timing != ISOLATED_ROLLUP_TIMING:
            raise AssertionError(f"Rollup schedule settings changed during isolation: {current_timing}")

        timing_patch = original_timing
        if restore_timing is None and current_settings.keys() == ISOLATED_ROLLUP_TIMING.keys():
            timing_patch = None
        _set_rollup_schedule(timing_patch, resource_version=resource["metadata"]["resourceVersion"])
        return True

    restore_settings()
    wait_until(description="restored rollup schedule", timeout=180, interval=2)(
        lambda: _rollup_schedule(_read_rollup_cronjob(batch, namespace))
        == tuple(checkpoint["original_schedule"])
    )()


@contextmanager
def _isolated_rollup_schedule(
    state: dict, *, publish: Callable[[], None] | None = None,
) -> Iterator[dict]:
    """Drain existing Jobs and establish the schedule guard for the snapshot."""
    batch = state["batch_api"]
    namespace = state["namespace"]
    resource = _mlflow_cr(client.CustomObjectsApi())
    settings = resource["spec"].get("traceRollups")
    timing = (
        {key: settings.get(key) for key in ISOLATED_ROLLUP_TIMING}
        if settings is not None else None
    )
    expected_schedule = (
        (timing or {}).get("schedule") or DEFAULT_SCHEDULE[0],
        (timing or {}).get("timeZone") or DEFAULT_SCHEDULE[1],
    )
    cronjob = _read_rollup_cronjob(batch, namespace)
    assert cronjob.metadata.uid == state["cronjob"].metadata.uid, "Rollup CronJob was replaced before isolation"
    assert cronjob.spec.suspend is not True, "Trace-rollup scheduling is suspended"
    assert _rollup_schedule(cronjob) == expected_schedule, (
        "Rollup CronJob does not yet reflect the MLflow resource schedule"
    )
    checkpoint = {
        "cronjob_uid": cronjob.metadata.uid,
        "original_schedule": expected_schedule,
        "restore_timing": timing,
    }

    @wait_until(
        description="isolated rollup schedule and finished Jobs",
        timeout=180,
        interval=2,
    )
    def jobs_drained() -> bool:
        live = _read_rollup_cronjob(batch, namespace)
        assert live.metadata.uid == cronjob.metadata.uid, "Rollup CronJob was replaced"
        if _rollup_schedule(live) != (ROLLUPS_TEST_SCHEDULE, ROLLUPS_TEST_TIME_ZONE):
            return False
        jobs = _owned_rollup_jobs(state, cronjob.metadata.uid)
        for job in jobs:
            if not job.status or not any(
                condition.status == "True" and condition.type in {"Complete", "Failed"}
                for condition in job.status.conditions or []
            ):
                return False
        checkpoint["job_uids"] = sorted(job.metadata.uid for job in jobs)
        checkpoint["last_schedule_time"] = _last_rollup_schedule_time(live)
        return True

    latest_cronjob = _read_rollup_cronjob(batch, namespace)
    assert (
        latest_cronjob.metadata.uid == cronjob.metadata.uid
        and latest_cronjob.metadata.resource_version == cronjob.metadata.resource_version
    ), "Rollup CronJob changed before isolation"
    restore_required = True
    try:
        try:
            _set_rollup_schedule(ISOLATED_ROLLUP_TIMING, resource_version=resource["metadata"]["resourceVersion"])
        except ApiException as exc:
            if exc.status == 409:
                # The version precondition rejected the patch, so there is nothing to undo.
                restore_required = False
            raise
        jobs_drained()
        prepare_rollup_cronjob(state)
        yield checkpoint
        _verify_rollup_schedule_isolation(state, checkpoint)
        if publish is not None:
            publish()
            restore_required = False
    finally:
        if restore_required:
            _restore_rollup_schedule(batch, namespace, checkpoint)


def seed_rollups(test_context: TestContext, *, source_gate: str) -> None:
    workspace = test_context.active_workspace
    runtime_version = _runtime_version(workspace)
    _select_source(runtime_version, source_gate=source_gate)
    source = normalize_mlflow_version(runtime_version)
    if source_gate == "3.14":
        assert Version(runtime_version).public == "3.14.0", (
            f"Expected MLflow 3.14.0, got {runtime_version}"
        )
        with _backend(test_context) as spec:
            _verify_operator_defaults(spec)
            _verify_rhoai_schema(test_context.trace_rollups_state["database_connection"], target=False)
            identity = mlflow_upgrade_state(client.CustomObjectsApi())
            dataset = seed_baseline(test_context, identity)
        _write_handoff(test_context, {"source_version": source, **dataset})
        return

    dataset = {"source_version": source}
    # A failed backend cleanup must also restore the original schedule.
    with ExitStack() as isolation, _backend(test_context):
        state = test_context.trace_rollups_state
        connection = state["database_connection"]
        prepare_rollup_cronjob(state)
        checkpoint = isolation.enter_context(_isolated_rollup_schedule(
            state, publish=lambda: _write_handoff(test_context, dataset),
        ))
        test_context.upgrade_state["current_experiment"] = {"experiment_name": ROLLUP_EXPERIMENT_NAME}
        action_ensure_upgrade_experiment(test_context)
        action_seed_trace_rollup_traces(test_context)
        validate_trace_rollup_traces_seeded(test_context)
        dataset.update({
            "experiment_id": test_context.active_experiment_id,
            "start_time_ms": state["start_time_ms"],
            "end_time_ms": state["end_time_ms"],
            "latencies_by_day": {
                day.isoformat(): values for day, values in state["trace_latencies_by_day"].items()
            },
        })
        action_run_trace_rollup_job(test_context)
        action_read_trace_rollup_rows(test_context)
        validate_trace_rollup_rows(test_context)
        dataset["rows"] = _snapshot(connection, test_context.active_experiment_id)
        assert dataset["rows"], "No materialized trace metric rows to preserve"
        dataset["schedule_isolation"] = checkpoint


@retry(
    description="publishing the trace-rollup upgrade handoff",
    max_attempts=4,
    retry_rules=KUBERNETES_TRANSIENT_RETRY_RULES,
)
def _write_handoff(test_context: TestContext, dataset: dict) -> None:
    source = dataset["source_version"]
    upsert_pre_upgrade_version_configmap(
        source,
        handoff_data={ROLLUP_DATASET_KEY: json.dumps(dataset), MIGRATION_OBSERVATION_KEY: ""},
    )
    test_context.upgrade_observed_state["pre_upgrade_version"] = source


def read_rollup_handoff(core: client.CoreV1Api, workspace: str) -> tuple[client.V1ConfigMap, dict] | None:
    """Return the published rollup dataset and the ConfigMap holding its evidence."""
    try:
        selector = core.read_namespaced_config_map(
            Config.UPGRADE_VERSION_CONFIGMAP_NAME, workspace, _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
        )
    except ApiException as exc:
        if exc.status != 404:
            raise
        return None

    selection = selector.data or {}
    source = normalize_mlflow_version(selection.get(Config.UPGRADE_VERSION_CONFIGMAP_KEY, ""))
    handoff = selector
    if ROLLUP_DATASET_KEY not in selection:
        try:
            handoff = core.read_namespaced_config_map(
                LEGACY_HANDOFF_NAME, workspace, _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
            return None

    dataset = json.loads(handoff.data[ROLLUP_DATASET_KEY])
    dataset_source = normalize_mlflow_version(dataset["source_version"])
    assert dataset_source == source, (
        f"Rollup dataset source {dataset_source} does not match recorded source {source}"
    )
    return handoff, dataset


def verify_rollups(test_context: TestContext, *, source_gate: str) -> None:
    selected = get_pre_upgrade_version_from_configmap()
    _select_source(selected, source_gate=source_gate)
    workspace = test_context.active_workspace
    handoff = read_rollup_handoff(client.CoreV1Api(), workspace)
    assert handoff is not None, "No trace-rollup dataset was published for this upgrade"
    configmap, dataset = handoff
    assert normalize_mlflow_version(dataset["source_version"]) == selected, (
        "The rollup upgrade source changed after post-upgrade test selection"
    )
    if source_gate == "3.14":
        _verify_rhoai_upgrade(test_context, dataset)
        return
    checkpoint = dataset["schedule_isolation"]
    try:
        if Config.OPENSHIFT_TRACE_ROLLUP_UPGRADE:
            observation = json.loads(configmap.data.get(MIGRATION_OBSERVATION_KEY) or "null")
            assert observation and observation["cronjob_uid"] == checkpoint["cronjob_uid"], (
                "Missing live migration suspension evidence. Run the rollup migration observer "
                "before triggering the upgrade from MLflow 3.17 or newer."
            )
        _verify_preserved_rollups(test_context, dataset, workspace)
    finally:
        _restore_rollup_schedule(client.BatchV1Api(), Config.MLFLOW_NAMESPACE, checkpoint)


def _verify_preserved_rollups(test_context: TestContext, dataset: dict, workspace: str) -> None:
    experiment_id = dataset["experiment_id"]
    experiment = test_context.user_client.get_experiment_by_name(ROLLUP_EXPERIMENT_NAME)
    assert experiment is not None and experiment.experiment_id == experiment_id

    with _backend(test_context) as spec:
        timing = spec.get("traceRollups") or {}
        assert all(timing.get(key) == value for key, value in ISOLATED_ROLLUP_TIMING.items()), (
            "MLflow resource lost its isolated rollup schedule across the upgrade"
        )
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
        checkpoint = dataset["schedule_isolation"]
        _verify_rollup_schedule_isolation(state, checkpoint)
        assert _table_exists(connection), "Migration did not create the rollup schema"
        assert _snapshot(connection, experiment_id) == dataset["rows"], (
            f"Trace rollup rows changed across migration for experiment {experiment_id}"
        )
        _validate_rollup_results(test_context)
        _verify_rollup_schedule_isolation(state, checkpoint)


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
        verify_migration_rollup_suspension(state, target_identity, cronjob)
        verify_baseline(test_context, dataset)
        name = _await_scheduled_rollup(state)
        with _isolated_rollup_schedule(state):
            verify_initial_rollups(test_context, dataset, name)


def _verify_rollup_aging(test_context: TestContext, core: client.CoreV1Api, workspace: str) -> None:
    try:
        handoff = core.read_namespaced_config_map(MAINTENANCE_HANDOFF_NAME, workspace)
    except ApiException as exc:
        if exc.status != 404:
            raise
        pytest.fail("Run the rollup maintenance test before natural aging")
    aging = (handoff.data or {}).get("maintenance")
    assert aging is not None, "Run the rollup maintenance test before natural aging"

    def save_checkpoint(checkpoint: dict) -> None:
        core.patch_namespaced_config_map(
            MAINTENANCE_HANDOFF_NAME,
            workspace,
            {
                "metadata": {"resourceVersion": handoff.metadata.resource_version},
                "data": {"maintenance": json.dumps(checkpoint)},
            },
        )

    check_aging(test_context, json.loads(aging), save_checkpoint=save_checkpoint)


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
            _verify_rollup_aging(test_context, core, workspace)
            return

        handoff = read_rollup_handoff(core, workspace)
        dataset = handoff[1] if handoff is not None else {}
        if dataset.get("source_version") == "3.14":
            # Give the scheduler the first pass over any seeded 3.14 data.
            _verify_operator_defaults(spec)
            identity = mlflow_upgrade_state(client.CustomObjectsApi(), dataset["platform"]["mlflow_uid"])
            state["mlflow_available_at"] = identity["available_at"]
            _await_scheduled_rollup(state)
        with _isolated_rollup_schedule(state):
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
