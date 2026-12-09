"""Exercise migration evidence when Job status changes between API reads."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from urllib3.exceptions import MaxRetryError, NewConnectionError

from tests.upgrade import watch_rollup_migration as observer


@pytest.fixture(scope="module", autouse=True)
def create_experiments_and_runs() -> dict:
    """Skip the integration bootstrap for these observer tests."""
    return {}


def migration_resources(recorded_uid):
    owner = client.V1OwnerReference(
        api_version="mlflow.opendatahub.io/v1",
        kind="MLflow",
        name="mlflow",
        uid="mlflow-uid",
        controller=True,
    )
    metadata = client.V1ObjectMeta(
        name="migration",
        uid="migration-uid",
        owner_references=[owner],
        annotations=(
            {observer.SUSPENDED_ROLLUP_CRONJOB_UID_ANNOTATION: recorded_uid} if recorded_uid else None
        ),
    )
    active = client.V1Job(metadata=metadata, status=client.V1JobStatus(active=1))
    succeeded = client.V1Job(metadata=metadata, status=client.V1JobStatus(succeeded=1))
    timing = observer.ISOLATED_ROLLUP_TIMING
    cronjobs = [
        SimpleNamespace(
            metadata=client.V1ObjectMeta(uid="rollup-uid", owner_references=[owner]),
            spec=SimpleNamespace(suspend=suspend, schedule=timing["schedule"], time_zone=timing["timeZone"]),
        )
        for suspend in (False, True, False)
    ]
    return active, succeeded, cronjobs


@pytest.mark.parametrize(
    ("recorded_uid", "error"),
    [
        ("rollup-uid", None),
        (None, "Did not observe rollup suspension"),
        ("other-rollup-uid", "recorded suspension of a different rollup CronJob"),
    ],
)
def test_migration_succeeds_between_job_reads(recorded_uid, error):
    active, succeeded, cronjobs = migration_resources(recorded_uid)
    batch = Mock()
    batch.read_namespaced_cron_job.side_effect = cronjobs
    batch.list_namespaced_job.side_effect = [
        client.V1JobList(items=jobs) for jobs in ([], [active], [succeeded], [succeeded])
    ]

    if error:
        with pytest.raises(RuntimeError, match=error):
            observer.observe_migration(batch, "mlflow", "mlflow-uid", "rollup-uid", timeout=10)
    else:
        assert observer.observe_migration(batch, "mlflow", "mlflow-uid", "rollup-uid", timeout=10) == {
            "cronjob_uid": "rollup-uid",
            "migration_job": "migration",
            "migration_job_uid": "migration-uid",
        }


@pytest.mark.parametrize(
    "read_failure",
    [
        pytest.param(ApiException(status=503), id="service-unavailable"),
        pytest.param(
            MaxRetryError(None, "/apis/batch/v1", reason=NewConnectionError(None, "connection refused")),
            id="connection-refused",
        ),
    ],
)
def test_observer_retries_transient_reads_after_sampling_suspension(read_failure):
    active, succeeded, (initial, suspended, resumed) = migration_resources(None)
    batch = Mock()
    batch.read_namespaced_cron_job.side_effect = [initial, suspended, read_failure, resumed]
    batch.list_namespaced_job.side_effect = [
        client.V1JobList(items=jobs) for jobs in ([], [active], [active], [succeeded], [succeeded])
    ]

    observation = observer.observe_migration(batch, "mlflow", "mlflow-uid", "rollup-uid", timeout=10)

    assert observation["migration_job_uid"] == "migration-uid"
    assert batch.read_namespaced_cron_job.call_count == 4


def test_observer_propagates_forbidden_read():
    _, succeeded, (initial, _, resumed) = migration_resources("rollup-uid")
    batch = Mock()
    batch.read_namespaced_cron_job.side_effect = [initial, ApiException(status=403), resumed]
    batch.list_namespaced_job.side_effect = [
        client.V1JobList(items=jobs) for jobs in ([], [succeeded], [succeeded])
    ]

    with pytest.raises(ApiException) as error:
        observer.observe_migration(batch, "mlflow", "mlflow-uid", "rollup-uid", timeout=10)

    assert error.value.status == 403
    assert batch.read_namespaced_cron_job.call_count == 2
