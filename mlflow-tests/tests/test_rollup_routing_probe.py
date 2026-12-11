"""Regression coverage for restoring the SQL rollup routing probe."""

from unittest.mock import MagicMock, Mock, call

import pytest
from psycopg2 import OperationalError

from mlflow_tests.utils.wait import WaitTimeoutError, wait_until
from tests.actions import trace_rollups_actions as actions
from tests.upgrade import rollup_upgrade


@pytest.fixture(scope="module", autouse=True)
def create_experiments_and_runs() -> dict:
    """Skip the integration bootstrap for these restoration tests."""
    return {}


@pytest.fixture
def changes():
    return [("rollups", 1, {"sample_count": 3}, {"sample_count": 4})]


def test_restore_reconnects_with_a_fresh_forward_until_postgres_is_ready(monkeypatch, changes):
    monkeypatch.setattr(
        rollup_upgrade, "wait_until", lambda **kwargs: wait_until(**{**kwargs, "interval": 0}),
    )
    old_connection = MagicMock(closed=1)
    old_connection.cursor.side_effect = OperationalError("connection lost")
    old_forward, failed_forward, new_forward = object(), object(), object()
    start_forward = Mock(side_effect=[(failed_forward, 15432), (new_forward, 25432)])
    stop_forward = Mock()
    pod = Mock(**{"metadata.name": "postgres", "status.phase": "Running"})
    core_api = Mock()
    core_api.list_namespaced_pod.side_effect = [Mock(items=[]), Mock(items=[pod]), Mock(items=[pod])]
    monkeypatch.setattr(actions, "_start_database_port_forward", start_forward)
    monkeypatch.setattr(actions, "_stop_database_port_forward", stop_forward)
    new_connection = MagicMock(closed=0)
    restored_cursor = new_connection.cursor.return_value.__enter__.return_value
    restored_cursor.rowcount = 1
    connect = Mock(side_effect=[OperationalError("database is starting"), new_connection])
    monkeypatch.setattr(actions.psycopg2, "connect", connect)
    monkeypatch.setattr(actions, "_database_query", Mock(return_value="tracking"))
    state = {
        "core_api": core_api,
        "database": "tracking",
        "database_connection": old_connection,
        "database_port_forward": old_forward,
    }
    state["reconnect_database"] = lambda: actions._connect_rollup_database(
        state, "postgresql://postgres/tracking?sslmode=disable",
    )

    rollup_upgrade._restore_routing_probe(state, changes)

    old_connection.close.assert_called_once_with()
    assert core_api.list_namespaced_pod.call_count == 3
    assert start_forward.call_args_list == [call("postgres"), call("postgres")]
    assert [attempt.kwargs["port"] for attempt in connect.call_args_list] == ["15432", "25432"]
    assert [attempt.args[0] for attempt in stop_forward.call_args_list if attempt.args[0] is not None] == [
        old_forward, failed_forward,
    ]
    assert state["database_port_forward"] is new_forward
    assert state["database_connection"] is new_connection
    assert restored_cursor.execute.call_args.args[1] == (3, 1, 4)


@pytest.mark.parametrize("original_row_found", [True, False])
def test_restore_checks_original_values_after_a_lost_commit_response(changes, original_row_found):
    old_connection = MagicMock(closed=1)
    old_connection.cursor.side_effect = OperationalError("commit response lost")
    new_connection = MagicMock(closed=0)
    cursor = new_connection.cursor.return_value.__enter__.return_value
    cursor.rowcount = 0
    cursor.fetchone.return_value = (1,) if original_row_found else None
    state = {"database_connection": old_connection}
    reconnect = Mock(side_effect=lambda: state.update(database_connection=new_connection))
    state["reconnect_database"] = reconnect

    if original_row_found:
        rollup_upgrade._restore_routing_probe(state, changes)
    else:
        with pytest.raises(AssertionError, match="row 1 changed during the routing check"):
            rollup_upgrade._restore_routing_probe(state, changes)

    reconnect.assert_called_once_with()
    assert [statement.args[1] for statement in cursor.execute.call_args_list] == [(3, 1, 4), (1, 3)]


def test_restore_reports_unavailable_database_at_the_deadline(monkeypatch, changes):
    monkeypatch.setattr(rollup_upgrade, "ROUTING_PROBE_RESTORE_TIMEOUT_SECONDS", 0)
    connection = MagicMock(closed=1)
    connection.cursor.side_effect = OperationalError("connection lost")
    reconnect = Mock(side_effect=actions.RollupDatabaseUnavailable("PostgreSQL is starting"))
    state = {"database_connection": connection, "reconnect_database": reconnect}

    with pytest.raises(WaitTimeoutError, match="restoring routing probe rows"):
        rollup_upgrade._restore_routing_probe(state, changes)

    reconnect.assert_called_once_with()
