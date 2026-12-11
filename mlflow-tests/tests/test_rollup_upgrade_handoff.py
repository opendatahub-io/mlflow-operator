"""Regression coverage for publishing the trace-rollup upgrade handoff."""

import json
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kubernetes import client
from kubernetes.client.exceptions import ApiException

from mlflow_tests.utils.wait import wait_until
from tests.constants.config import Config
from tests.upgrade import rollup_upgrade, trace_rollups, utils, watch_rollup_migration


@pytest.fixture(scope="module", autouse=True)
def create_experiments_and_runs() -> dict:
    """Skip the integration bootstrap for these handoff tests."""
    return {}


@pytest.mark.parametrize("existing_selector", [False, True])
def test_rollup_seed_publishes_dataset_with_version(monkeypatch, existing_selector):
    core = Mock()
    monkeypatch.setattr(utils.ClientManager, "create_k8s_client", lambda: (core, None))
    # A 503 after the patch was applied must be safe to retry.
    if existing_selector:
        core.create_namespaced_config_map.side_effect = ApiException(status=409)
        core.patch_namespaced_config_map.side_effect = [ApiException(status=503), None]
    context = SimpleNamespace(upgrade_observed_state={})
    dataset = {"source_version": "3.17", "schedule_isolation": {"cronjob_uid": "rollups"}}

    trace_rollups._write_handoff(context, dataset)

    expected = {
        Config.UPGRADE_VERSION_CONFIGMAP_KEY: "3.17",
        trace_rollups.ROLLUP_DATASET_KEY: json.dumps(dataset),
        trace_rollups.MIGRATION_OBSERVATION_KEY: "",
    }
    for attempt in core.create_namespaced_config_map.call_args_list:
        assert attempt.kwargs["body"].metadata.name == Config.UPGRADE_VERSION_CONFIGMAP_NAME
        assert attempt.kwargs["body"].data == expected
    if existing_selector:
        assert core.patch_namespaced_config_map.call_count == 2
        for attempt in core.patch_namespaced_config_map.call_args_list:
            assert attempt.kwargs["name"] == Config.UPGRADE_VERSION_CONFIGMAP_NAME
            assert attempt.kwargs["body"] == {"data": expected}
    else:
        core.patch_namespaced_config_map.assert_not_called()
    assert context.upgrade_observed_state["pre_upgrade_version"] == "3.17"


@pytest.mark.parametrize("legacy", [False, True])
def test_rollup_reader_accepts_completed_handoffs(legacy):
    core = Mock()
    dataset = {"source_version": "3.17"}
    selector = client.V1ConfigMap(data={Config.UPGRADE_VERSION_CONFIGMAP_KEY: "3.17"})
    if legacy:
        handoff = client.V1ConfigMap(data={trace_rollups.ROLLUP_DATASET_KEY: json.dumps(dataset)})
        core.read_namespaced_config_map.side_effect = [selector, handoff]
    else:
        selector.data[trace_rollups.ROLLUP_DATASET_KEY] = json.dumps(dataset)
        handoff = selector
        core.read_namespaced_config_map.return_value = handoff

    assert trace_rollups.read_rollup_handoff(core, "workspace") == (handoff, dataset)


def test_rollup_reader_does_not_accept_an_orphaned_legacy_dataset():
    core = Mock()
    core.read_namespaced_config_map.side_effect = [
        ApiException(status=404),
        client.V1ConfigMap(data={trace_rollups.ROLLUP_DATASET_KEY: '{"source_version": "3.17"}'}),
    ]

    assert trace_rollups.read_rollup_handoff(core, "workspace") is None
    assert core.read_namespaced_config_map.call_count == 1


def test_rollup_reader_rejects_a_legacy_dataset_from_a_different_source():
    core = Mock()
    core.read_namespaced_config_map.side_effect = [
        client.V1ConfigMap(data={Config.UPGRADE_VERSION_CONFIGMAP_KEY: "3.17"}),
        client.V1ConfigMap(data={trace_rollups.ROLLUP_DATASET_KEY: '{"source_version": "3.14"}'}),
    ]

    with pytest.raises(AssertionError, match="Rollup dataset source 3.14 does not match recorded source 3.17"):
        trace_rollups.read_rollup_handoff(core, "workspace")


@pytest.mark.parametrize("response", ["success", "rejected", "accepted", "dataset_changed", "other_evidence"])
def test_observer_adds_evidence_to_the_published_configmap(monkeypatch, response):
    core = Mock()
    core.read_namespaced_config_map.return_value = client.V1ConfigMap(
        metadata=client.V1ObjectMeta(
            name=Config.UPGRADE_VERSION_CONFIGMAP_NAME, uid="handoff", resource_version="123",
        ),
        data={
            Config.UPGRADE_VERSION_CONFIGMAP_KEY: "3.17",
            trace_rollups.ROLLUP_DATASET_KEY: json.dumps({
                "source_version": "3.17", "schedule_isolation": {"cronjob_uid": "rollups"},
            }),
            trace_rollups.MIGRATION_OBSERVATION_KEY: "",
        },
    )
    custom = Mock()
    custom.get_cluster_custom_object.return_value = {"metadata": {"uid": "mlflow-uid"}}
    observation = {"cronjob_uid": "rollups", "migration_job_uid": "migration", "migration_job": "job"}
    observe = Mock(return_value=observation)
    monkeypatch.setattr(sys, "argv", ["observer", "--namespace", "mlflow", "--workspace", "workspace"])
    monkeypatch.setattr(watch_rollup_migration.config, "load_kube_config", Mock())
    monkeypatch.setattr(client, "CoreV1Api", Mock(return_value=core))
    monkeypatch.setattr(client, "CustomObjectsApi", Mock(return_value=custom))
    monkeypatch.setattr(client, "BatchV1Api", Mock())
    monkeypatch.setattr(watch_rollup_migration, "observe_migration", observe)
    monkeypatch.setattr(
        watch_rollup_migration, "wait_until", lambda **kwargs: wait_until(**{**kwargs, "interval": 0}),
    )
    if response != "success":
        initial = core.read_namespaced_config_map.return_value
        current = deepcopy(initial)
        current.metadata.resource_version = "124"
        if response == "accepted":
            current.data[trace_rollups.MIGRATION_OBSERVATION_KEY] = json.dumps(observation)
        elif response == "dataset_changed":
            dataset = json.loads(current.data[trace_rollups.ROLLUP_DATASET_KEY])
            dataset["schedule_isolation"]["cronjob_uid"] = "different"
            current.data[trace_rollups.ROLLUP_DATASET_KEY] = json.dumps(dataset)
        elif response == "other_evidence":
            current.data[trace_rollups.MIGRATION_OBSERVATION_KEY] = json.dumps(
                {**observation, "migration_job_uid": "different"},
            )
        core.read_namespaced_config_map.side_effect = [initial, initial, current]
        core.patch_namespaced_config_map.side_effect = [ApiException(status=503), None]

    if response in {"dataset_changed", "other_evidence"}:
        with pytest.raises(RuntimeError, match="handoff changed|different migration evidence"):
            watch_rollup_migration.main()
    else:
        watch_rollup_migration.main()

    observe.assert_called_once()
    assert core.patch_namespaced_config_map.call_count == (2 if response == "rejected" else 1)
    name, workspace, patch = core.patch_namespaced_config_map.call_args.args
    assert (name, workspace) == (Config.UPGRADE_VERSION_CONFIGMAP_NAME, "workspace")
    assert patch["metadata"]["resourceVersion"] == ("124" if response == "rejected" else "123")
    assert json.loads(patch["data"][trace_rollups.MIGRATION_OBSERVATION_KEY]) == observation


@pytest.mark.parametrize(
    ("message", "job_name"),
    [
        ("Migration for generation 2 completed successfully", "mlflow-mg-3170-g2"),
        (
            "Migration Job mlflow-mg-3170-g1 from an earlier desired generation "
            "completed successfully; generation 2 rollout is ready",
            "mlflow-mg-3170-g1",
        ),
    ],
)
def test_upgrade_state_identifies_the_completed_migration_job(monkeypatch, message, job_name):
    monkeypatch.setattr(rollup_upgrade, "evidence", Mock())
    custom = Mock()
    custom.get_cluster_custom_object.return_value = {
        "metadata": {"uid": "instance"},
        "status": {
            "version": "v3.17.0",
            "conditions": [
                {"type": "Migration", "status": "True", "observedGeneration": 2, "message": message},
                {"type": "Available", "status": "True", "lastTransitionTime": "2026-10-23T17:00:00Z"},
            ],
        },
    }
    assert rollup_upgrade.mlflow_upgrade_state(custom) == {"mlflow_uid": "instance"}
    assert rollup_upgrade.mlflow_upgrade_state(custom, "instance")["migration_job"] == job_name


@pytest.mark.parametrize(
    ("created_before_migration", "recorded_uid", "succeeded", "error"),
    [
        (True, "rollups", 1, None),
        (True, None, 1, "recorded rollup CronJob UID None"),
        (True, "different", 1, "recorded rollup CronJob UID 'different'"),
        (False, None, 1, None),
        (False, "different", 1, "recorded rollup CronJob UID 'different'"),
        (False, None, 0, "did not succeed"),
    ],
)
def test_post_upgrade_checks_migration_job_suspension(created_before_migration, recorded_uid, succeeded, error):
    job_time = datetime(2026, 10, 23, tzinfo=timezone.utc)
    cronjob_time = job_time + timedelta(minutes=-1 if created_before_migration else 1)
    cronjob = SimpleNamespace(metadata=client.V1ObjectMeta(uid="rollups", creation_timestamp=cronjob_time))
    job_name = "mlflow-mg-3170-g2"
    owner = client.V1OwnerReference(
        api_version="mlflow.opendatahub.io/v1", kind="MLflow", name="mlflow", uid="instance", controller=True,
    )
    annotations = (
        {rollup_upgrade.SUSPENDED_ROLLUP_CRONJOB_UID_ANNOTATION: recorded_uid} if recorded_uid else {}
    )
    batch = Mock()
    batch.read_namespaced_job.return_value = client.V1Job(
        metadata=client.V1ObjectMeta(
            name=job_name, creation_timestamp=job_time, owner_references=[owner], annotations=annotations,
        ),
        status=client.V1JobStatus(succeeded=succeeded),
    )
    state = {"batch_api": batch, "namespace": "applications"}
    identity = {"migration_job": job_name, "mlflow_uid": "instance"}

    if error:
        with pytest.raises(AssertionError, match=error):
            rollup_upgrade.verify_migration_rollup_suspension(state, identity, cronjob)
    else:
        rollup_upgrade.verify_migration_rollup_suspension(state, identity, cronjob)

    batch.read_namespaced_job.assert_called_once_with(
        job_name, "applications", _request_timeout=trace_rollups.JOB_API_REQUEST_TIMEOUT_SECONDS,
    )


def _rollup_cronjob(schedule, time_zone, resource_version):
    return client.V1CronJob(
        metadata=client.V1ObjectMeta(uid="rollups", resource_version=resource_version),
        spec=client.V1CronJobSpec(
            schedule=schedule, time_zone=time_zone,
            job_template=client.V1JobTemplateSpec(),
        ),
    )


@pytest.fixture
def isolation_state(monkeypatch):
    settings = {"schedule": "0 4 * * *"}
    resource = {"metadata": {"resourceVersion": "456"}, "spec": {"traceRollups": settings}}
    monkeypatch.setattr(trace_rollups, "_mlflow_cr", Mock(return_value=resource))
    cronjob = _rollup_cronjob(*trace_rollups.DEFAULT_SCHEDULE, "100")
    state = {"batch_api": Mock(), "namespace": "mlflow", "cronjob": cronjob}
    set_schedule = Mock()
    monkeypatch.setattr(trace_rollups, "_set_rollup_schedule", set_schedule)
    live = _rollup_cronjob(settings["schedule"], trace_rollups.DEFAULT_SCHEDULE[1], "101")
    isolated = trace_rollups.ISOLATED_ROLLUP_TIMING
    read_cronjob = Mock(side_effect=[live, live, _rollup_cronjob(isolated["schedule"], isolated["timeZone"], "102")])
    monkeypatch.setattr(trace_rollups, "_read_rollup_cronjob", read_cronjob)
    monkeypatch.setattr(trace_rollups, "_owned_rollup_jobs", Mock(return_value=[]))
    monkeypatch.setattr(trace_rollups, "prepare_rollup_cronjob", Mock())
    restore = Mock()
    monkeypatch.setattr(trace_rollups, "_restore_rollup_schedule", restore)
    return state, read_cronjob, set_schedule, restore


@pytest.mark.parametrize("publication_error", [None, ApiException(status=403)])
def test_isolation_is_retained_only_after_successful_publication(monkeypatch, isolation_state, publication_error):
    state, _, set_schedule, restore = isolation_state
    steps = Mock()
    monkeypatch.setattr(trace_rollups, "_verify_rollup_schedule_isolation", steps.verify)
    steps.publish.side_effect = publication_error

    if publication_error is not None:
        with pytest.raises(ApiException):
            with trace_rollups._isolated_rollup_schedule(state, publish=steps.publish) as checkpoint:
                steps.seed()
        restore.assert_called_once_with(state["batch_api"], "mlflow", checkpoint)
    else:
        with trace_rollups._isolated_rollup_schedule(state, publish=steps.publish) as checkpoint:
            steps.seed()
        restore.assert_not_called()
    assert checkpoint["original_schedule"] == ("0 4 * * *", "Etc/UTC")
    assert checkpoint["restore_timing"] == {"schedule": "0 4 * * *", "timeZone": None}
    set_schedule.assert_called_once_with(trace_rollups.ISOLATED_ROLLUP_TIMING, resource_version="456")
    assert [call[0] for call in steps.mock_calls] == ["seed", "verify", "publish"]


@pytest.mark.parametrize(
    ("schedules", "message"),
    [
        (["0 2 * * *"], "does not yet reflect the MLflow resource schedule"),
        (["0 4 * * *", "0 6 * * *"], "changed before isolation"),
    ],
)
def test_isolation_aborts_if_the_cronjob_is_stale_or_changes(isolation_state, schedules, message):
    state, read_cronjob, set_schedule, restore = isolation_state
    read_cronjob.side_effect = [
        _rollup_cronjob(schedule, "Etc/UTC", str(index)) for index, schedule in enumerate(schedules)
    ]

    with pytest.raises(AssertionError, match=message):
        with trace_rollups._isolated_rollup_schedule(state):
            pytest.fail("Isolation started with a stale CronJob")

    set_schedule.assert_not_called()
    restore.assert_not_called()


def test_isolation_does_not_restore_over_a_concurrent_mlflow_edit(isolation_state):
    state, _, set_schedule, restore = isolation_state
    set_schedule.side_effect = ApiException(status=409)

    with pytest.raises(ApiException) as error:
        with trace_rollups._isolated_rollup_schedule(state):
            pytest.fail("Isolation started despite a resourceVersion conflict")

    assert error.value.status == 409
    set_schedule.assert_called_once_with(trace_rollups.ISOLATED_ROLLUP_TIMING, resource_version="456")
    restore.assert_not_called()


def test_isolation_checks_for_cleanup_if_the_patch_outcome_is_unknown(isolation_state):
    state, _, set_schedule, restore = isolation_state
    set_schedule.side_effect = ApiException(status=503)

    with pytest.raises(ApiException) as error:
        with trace_rollups._isolated_rollup_schedule(state):
            pytest.fail("Isolation started without a successful patch response")

    assert error.value.status == 503
    restore.assert_called_once()
