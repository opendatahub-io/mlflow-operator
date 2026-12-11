"""Trace data and rollup maintenance checks for the OpenShift upgrade."""

import hashlib
import json
import math
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import mlflow
import requests
from google.protobuf.json_format import MessageToDict
from mlflow.entities import Feedback
from mlflow.utils.workspace_utils import WORKSPACE_HEADER_NAME
from psycopg2 import InterfaceError, OperationalError, sql

from mlflow_tests.utils.wait import wait_until
from mlflow_tests.utils.workspace_names import isolation_workspace_name

from ..actions.job_utils import JOB_API_REQUEST_TIMEOUT_SECONDS, JOB_WAIT_TIMEOUT_SECONDS
from ..actions.trace_rollups_actions import (
    MLFLOW_API_GROUP,
    MLFLOW_API_PLURAL,
    MLFLOW_API_VERSION,
    MS_PER_DAY,
    NS_PER_MS,
    ROLLUPS_CONTAINER_NAME,
    RollupDatabaseUnavailable,
    action_run_trace_rollup_job,
    is_rollup_database_unavailable,
)
from ..constants.config import Config
from ..http_utils import get_mlflow_base_uri, get_requests_verify_value
from .rollup_comparison import (
    FAMILIES,
    compare_rollups,
    read_snapshot,
    rollup_keys,
    trace_partitions,
    utc_day,
)
from .utils import KUBERNETES_TRANSIENT_RETRY_RULES

PREFIX = "trace-rollup-upgrade"
EXPERIMENT_KIND = "mlflow.experimentKind"
EXPLICIT_KIND = "custom_model_development"
INFERRED_KIND = "genai_development_inferred"
SCHEDULED_TIMESTAMP = "batch.kubernetes.io/cronjob-scheduled-timestamp"
JOB_LABEL = "mlflow.opendatahub.io/trace-rollups-instance=mlflow"
DEFAULT_SCHEDULE = ("0 2 * * *", "Etc/UTC")
API_METRICS = "api/3.0/mlflow/traces/metrics"
LEGACY_TRACES = "api/2.0/mlflow/traces"
ROUTING_PROBE_RESTORE_TIMEOUT_SECONDS = 120
SUSPENDED_ROLLUP_CRONJOB_UID_ANNOTATION = (
    "mlflow.opendatahub.io/migration-suspended-rollup-cronjob-uid"
)


def evidence(name, data):
    directory = Path(os.environ.get("TEST_RESULTS_DIR", "test-results")) / PREFIX
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.json").write_text(
        json.dumps(data, indent=2, sort_keys=True, default=str) + "\n"
    )


@contextmanager
def _workspace(workspace, restore):
    mlflow.set_workspace(workspace)
    try:
        yield
    finally:
        mlflow.set_workspace(restore)


def _request(workspace, method, path, body=None):
    response = requests.request(
        method,
        f"{get_mlflow_base_uri()}/{path}",
        json=body,
        headers={
            "Authorization": f"Bearer {Config.K8_API_TOKEN}",
            WORKSPACE_HEADER_NAME: workspace,
        },
        timeout=Config.REQUEST_TIMEOUT,
        verify=get_requests_verify_value(),
    )
    response.raise_for_status()
    return response.json()


def _run(client, experiment_id, index):
    run = client.create_run(experiment_id, tags={"mlflow.runName": f"{PREFIX}-{index}"})
    run_id = run.info.run_id
    client.log_param(run_id, "fixture", index)
    client.log_metric(run_id, "score", 0.25, step=0)
    client.log_metric(run_id, "score", 0.75, step=1)
    client.set_terminated(run_id, status="FINISHED")
    return run_id


def _complete_trace(client, experiment_id, run_id, start_ms, duration, label, *,
                    status="OK", tokens=(7, 3), costs=(0.01, 0.02)):
    start_ns = start_ms * NS_PER_MS
    end_ns = (start_ms + duration) * NS_PER_MS
    root = client.start_trace(
        name=label, span_type="CHAIN", experiment_id=experiment_id,
        run_id=run_id, start_time_ns=start_ns, inputs={"fixture": label},
    )
    child = client.start_span(
        name="llm", trace_id=root.trace_id, parent_id=root.span_id, span_type="LLM",
        start_time_ns=start_ns + NS_PER_MS,
        attributes={
            "mlflow.llm.model": "qe-model",
            "mlflow.llm.provider": "qe-provider",
            "mlflow.chat.tokenUsage": {
                "input_tokens": tokens[0], "output_tokens": tokens[1], "total_tokens": sum(tokens),
            },
            "mlflow.llm.cost": {
                "input_cost": costs[0], "output_cost": costs[1], "total_cost": sum(costs),
            },
        },
    )
    client.end_span(
        trace_id=root.trace_id, span_id=child.span_id, end_time_ns=end_ns - NS_PER_MS,
        status=status, outputs={"fixture": label},
    )
    client.end_trace(trace_id=root.trace_id, end_time_ns=end_ns, status=status)
    mlflow.flush_trace_async_logging()
    trace = client.get_trace(root.trace_id, display=False)
    assert trace.info.execution_duration == duration and len(trace.data.spans) == 2
    assert trace.info.trace_metadata["mlflow.sourceRun"] == run_id
    return trace.trace_id


def _open_trace(workspace, experiment_id, run_id, start_ms, label):
    trace = _request(workspace, "POST", LEGACY_TRACES, {
        "experiment_id": experiment_id,
        "timestamp_ms": start_ms,
        "request_metadata": [{"key": "mlflow.sourceRun", "value": run_id}],
        "tags": [{"key": "mlflow.traceName", "value": label}],
    })["trace_info"]
    assert trace["status"] == "IN_PROGRESS"
    return trace["request_id"]


def _all_pages(search, **options):
    token = None
    while True:
        page = search(page_token=token, **options)
        yield from page
        token = page.token
        if not token:
            return


def _records(client, fixtures, workspace):
    records = {}
    isolation_workspace = isolation_workspace_name(workspace)
    for fixture in fixtures:
        experiment_id = fixture["id"]
        with _workspace(fixture["workspace"], workspace):
            experiment = client.get_experiment(experiment_id)
            experiment_record = MessageToDict(experiment.to_proto(), preserving_proto_field_name=True)
            experiment_record["tags"] = dict(experiment.tags)
            runs = {}
            for run in _all_pages(client.search_runs, experiment_ids=[experiment_id]):
                run_id = run.info.run_id
                history = {
                    metric: sorted(
                        (value.to_dictionary() for value in client.get_metric_history(run_id, metric)),
                        key=lambda point: (point["step"], point["timestamp"], point["value"]),
                    )
                    for metric in run.data.metrics
                }
                runs[run_id] = {"record": run.to_dictionary(), "metric_history": history}
            traces = {}
            for trace in _all_pages(client.search_traces, experiment_ids=[experiment_id], include_spans=True):
                record = json.loads(trace.to_json())
                spans = record["data"]["spans"]
                assert len(spans) == 2, f"Unexpected span count for {trace.trace_id}"
                spans.sort(key=lambda span: span["span_id"])
                assert trace.info.trace_metadata["mlflow.sourceRun"] in runs
                traces[trace.trace_id] = record
            assert len(runs) == fixture["runs"] and len(traces) == fixture["traces"], (
                f"Unexpected API inventory in {fixture['name']}: {len(runs)} runs, {len(traces)} traces"
            )
            records[experiment_id] = {"experiment": experiment_record, "runs": runs, "traces": traces}
        peer = isolation_workspace if fixture["workspace"] == workspace else workspace
        with _workspace(peer, workspace):
            assert client.get_experiment_by_name(fixture["name"]) is None, (
                f"{fixture['name']} was visible from workspace {peer}"
            )
    return records


def _digest(records):
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()


def _record_digests(records):
    return {
        experiment_id: {section: _digest(values) for section, values in record.items()}
        for experiment_id, record in records.items()
    }


def _analytics_body(experiment_id, day_start, day_end, view, metric, aggregation, **options):
    return {
        "experiment_ids": [experiment_id],
        "view_type": view,
        "metric_name": metric,
        "aggregations": [{"aggregation_type": aggregation}],
        "time_interval_seconds": 86400,
        "start_time_ms": day_start,
        "end_time_ms": day_end,
        **options,
    }


def _analytics(workspace, body):
    points = _request(workspace, "POST", API_METRICS, body)["data_points"]
    return sorted(points, key=lambda point: json.dumps(point.get("dimensions", {}), sort_keys=True))


def _baseline_analytics(fixtures, first_ms, last_ms):
    specs = (
        ("TRACES", "trace_count", "COUNT", {}),
        ("TRACES", "latency", "AVG", {}),
        ("TRACES", "latency", "AVG", {"time_interval_seconds": 3600}),
        ("TRACES", "total_tokens", "SUM", {}),
        ("TRACES", "trace_count", "COUNT", {"dimensions": ["trace_status"]}),
        ("SPANS", "total_cost", "SUM", {}),
        ("SPANS", "total_cost", "SUM", {"dimensions": ["span_model_name", "span_model_provider"]}),
    )
    measurements = []
    for fixture in fixtures:
        if not fixture["traces"]:
            continue
        for view, metric, aggregation, options in specs:
            body = _analytics_body(fixture["id"], first_ms, last_ms, view, metric, aggregation, **options)
            response = _analytics(fixture["workspace"], body)
            assert response, f"No analytics points for {fixture['name']} {view} {metric}"
            measurements.append({"request": body, "response": response})
    return measurements


def _compare_analytics(expected, observed):
    assert len(expected) == len(observed)
    for before, after in zip(expected, observed, strict=True):
        assert before["request"] == after["request"]
        assert len(before["response"]) == len(after["response"])
        for left, right in zip(before["response"], after["response"], strict=True):
            assert left.get("dimensions", {}) == right.get("dimensions", {})
            assert left["values"].keys() == right["values"].keys()
            for key, value in left["values"].items():
                actual = right["values"][key]
                equal = value == actual if value is None or actual is None else math.isclose(
                    value, actual, rel_tol=1e-12, abs_tol=1e-12
                )
                assert equal, f"{before['request']}: expected {value}, got {actual}"


def seed_baseline(test_context, mlflow_identity):
    client = test_context.user_client
    workspace = test_context.active_workspace
    runs_per_experiment = int(os.environ.get("RHOAI_TRACE_ROLLUP_RUNS_PER_EXPERIMENT", "3"))
    assert runs_per_experiment >= 2, "Use at least two runs per traced experiment"
    first_ms = (time.time_ns() // NS_PER_MS // MS_PER_DAY - 5) * MS_PER_DAY
    fixtures = []
    for label, namespace, kind, traced in (
        ("historical", workspace, None, True),
        ("explicit", workspace, EXPLICIT_KIND, True),
        ("isolation", isolation_workspace_name(workspace), None, True),
        ("empty", workspace, None, False),
    ):
        name = f"{PREFIX}-{label}"
        with _workspace(namespace, workspace):
            tags = {"upgrade.validation": name}
            if kind:
                tags[EXPERIMENT_KIND] = kind
            experiment_id = client.create_experiment(name, tags=tags)
            run_count = runs_per_experiment if traced else 1
            for index in range(run_count):
                run_id = _run(client, experiment_id, index)
                if not traced:
                    continue
                # At least two same-day traces in distinct hours and states.
                start_ms = first_ms + (index // 8 % 2) * MS_PER_DAY + (index % 8 + 1) * 3_600_000
                trace_id = _complete_trace(
                    client, experiment_id, run_id, start_ms, 100 + index * 10, f"{name}-{index}",
                    status="ERROR" if index % 2 else "OK",
                )
                mlflow.log_feedback(trace_id=trace_id, name="qe-score", value=0.25 if index % 2 else 0.75)
            assert client.get_experiment(experiment_id).tags == tags
        fixtures.append({
            "id": experiment_id, "name": name, "workspace": namespace, "kind": kind,
            "runs": run_count, "traces": run_count if traced else 0,
        })

    records = _records(client, fixtures, workspace)
    last_ms = first_ms + 2 * MS_PER_DAY - 1
    analytics = _baseline_analytics(fixtures, first_ms, last_ms)
    evidence("source-records", records)
    evidence("source-analytics", analytics)
    return {
        "platform": mlflow_identity, "fixtures": fixtures,
        "first_ms": first_ms, "last_ms": last_ms,
        "records": _record_digests(records), "analytics": analytics,
    }


def verify_baseline(test_context, dataset):
    fixtures = dataset["fixtures"]
    records = _records(test_context.user_client, fixtures, test_context.active_workspace)
    evidence("upgraded-records", records)
    for fixture in fixtures:
        record = records[fixture["id"]]
        tags = record["experiment"]["tags"]
        if fixture["traces"] and not fixture["kind"]:
            assert tags.pop(EXPERIMENT_KIND, None) == INFERRED_KIND
    assert _record_digests(records) == dataset["records"], (
        "Experiment, run, metric history, trace or span payload changed across the upgrade"
    )
    analytics = _baseline_analytics(fixtures, dataset["first_ms"], dataset["last_ms"])
    evidence("upgraded-analytics", analytics)
    _compare_analytics(dataset["analytics"], analytics)


def mlflow_upgrade_state(custom_api, expected_uid=None):
    resource = custom_api.get_cluster_custom_object(
        MLFLOW_API_GROUP, MLFLOW_API_VERSION, MLFLOW_API_PLURAL, "mlflow"
    )
    identity = {"mlflow_uid": resource["metadata"]["uid"]}
    if expected_uid is not None:
        assert identity["mlflow_uid"] == expected_uid, "The MLflow resource was replaced"
        conditions = {condition["type"]: condition for condition in resource["status"]["conditions"]}
        assert conditions["Migration"]["status"] == "True"
        assert conditions["Available"]["status"] == "True"
        migration = conditions["Migration"]
        generation = migration["observedGeneration"]
        version_key = re.sub(r"[^a-zA-Z0-9]", "", resource["status"]["version"]).lower().removeprefix("v")
        earlier_job = re.match(r"Migration Job (\S+) from an earlier desired generation ", migration["message"])
        identity["migration_job"] = (
            earlier_job[1] if earlier_job else f"mlflow-mg-{version_key}-g{generation}"
        )
        evidence("mlflow-migration", {
            "identity": identity, "conditions": conditions,
        })
        identity["available_at"] = conditions["Available"]["lastTransitionTime"]
    return identity


def owned_by_mlflow(resource, mlflow_uid):
    return any(
        owner.controller and owner.kind == "MLflow" and owner.uid == mlflow_uid
        for owner in resource.metadata.owner_references or []
    )


def verify_migration_rollup_suspension(state, identity, cronjob):
    job_name = identity["migration_job"]
    job = state["batch_api"].read_namespaced_job(
        job_name, state["namespace"], _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
    )
    assert owned_by_mlflow(job, identity["mlflow_uid"]), f"Migration Job {job_name} has the wrong MLflow owner"
    assert job.status and job.status.succeeded, f"Migration Job {job_name} did not succeed"
    annotations = job.metadata.annotations or {}
    recorded_uid = annotations.get(SUSPENDED_ROLLUP_CRONJOB_UID_ANNOTATION)
    # An upgrade that introduces rollups can create the CronJob after the migration Job.
    if recorded_uid is None and cronjob.metadata.creation_timestamp >= job.metadata.creation_timestamp:
        return
    assert recorded_uid == cronjob.metadata.uid, (
        f"Migration Job {job_name} recorded rollup CronJob UID {recorded_uid!r}, "
        f"expected {cronjob.metadata.uid!r}"
    )


def _check_rollup_snapshot(snapshot, assessment_partitions, stage, *, before_day):
    evidence(f"{stage}-snapshot", snapshot)
    assert before_day is not None, f"The {stage} rollup Job crossed UTC midnight without recording its cutoff"
    traces = {(row["experiment_id"], row["request_id"]) for row in snapshot["traces"]}
    for raw_table in ("spans", "assessments"):
        assert all((row["experiment_id"], row["trace_id"]) in traces for row in snapshot[raw_table]), (
            f"Orphan {raw_table} in {stage} snapshot"
        )
    comparison = compare_rollups(snapshot, before_day=before_day, assessment_partitions=assessment_partitions)
    evidence(f"{stage}-comparison", comparison)


def _job_details(state, name, stage):
    namespace = state["namespace"]
    job = state["batch_api"].read_namespaced_job(name, namespace, _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS)
    pods = state["core_api"].list_namespaced_pod(
        namespace, label_selector=f"job-name={name}", _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
    )
    completed_pods = [pod for pod in pods.items if pod.status.phase == "Succeeded"]
    assert len(completed_pods) == 1, f"Expected a completed Pod for rollup Job {name}"
    pod = completed_pods[0]
    logs = state["core_api"].read_namespaced_pod_log(
        pod.metadata.name, namespace, container=ROLLUPS_CONTAINER_NAME,
        _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
    )
    rollup_container = next(
        (status for status in pod.status.container_statuses or [] if status.name == ROLLUPS_CONTAINER_NAME),
        None,
    )
    terminated = rollup_container.state.terminated if rollup_container and rollup_container.state else None
    container_start = terminated.started_at if terminated else None
    container_end = terminated.finished_at if terminated else None
    cutoff_matches = re.findall(r"SQL trace rollup cutoff_ms=(\d+)\b", logs)
    assert len(cutoff_matches) <= 1, f"Multiple rollup cutoffs reported by Job {name}"
    cutoff_ms = int(cutoff_matches[0]) if cutoff_matches else None
    before_day = None
    if cutoff_ms is not None:
        before_day = datetime.fromtimestamp(cutoff_ms // 1000, timezone.utc).date()
    elif container_start and container_end:
        # Older Jobs did not publish the cutoff. It is still unambiguous if
        # the successful container ran entirely within one UTC day.
        start_day = container_start.astimezone(timezone.utc).date()
        if start_day == container_end.astimezone(timezone.utc).date():
            before_day = start_day - timedelta(days=1)
    statistics = {}
    for family, built, emptied, deferred, failed, cap in re.findall(
        r"maintenance (\w+): built=(\d+), emptied=(\d+), deferred=(\d+), failed=(\d+), skipped_cap=(\d+)",
        logs,
    ):
        statistics[family] = dict(zip(
            ("built", "emptied", "deferred", "failed", "skipped_cap"),
            map(int, (built, emptied, deferred, failed, cap)),
            strict=True,
        ))
    report = {
        "name": name, "uid": job.metadata.uid, "created": job.metadata.creation_timestamp,
        "start": job.status.start_time, "completion": job.status.completion_time,
        "container_start": container_start, "container_end": container_end,
        "cutoff_ms": cutoff_ms, "comparison_before_day": before_day,
        "scheduled": (job.metadata.annotations or {}).get(SCHEDULED_TIMESTAMP),
        "owners": [owner.to_dict() for owner in job.metadata.owner_references or []],
        "logs": logs, "statistics": statistics,
    }
    if stage == "scheduled":
        available_at = datetime.fromisoformat(state["mlflow_available_at"].replace("Z", "+00:00"))
        report["delay_from_mlflow_availability_seconds"] = (
            job.status.start_time - available_at
        ).total_seconds()
    evidence(f"{stage}-job", report)
    assert statistics.keys() == FAMILIES.keys(), f"Missing rollup statistics for {name}"
    assert all(not values["failed"] and not values["skipped_cap"] for values in statistics.values())
    return statistics, before_day


def _manual_job(test_context, stage):
    action_run_trace_rollup_job(test_context)
    state = test_context.trace_rollups_state
    _, before_day = _job_details(state, state["rollup_job_names"][-1], stage)
    return before_day


def _joined_rollups(snapshot, *, exclude=()):
    return {
        family: {key: row for key, row in rollup_keys(snapshot, family).items() if key[0] not in exclude}
        for family in FAMILIES
    }


def _expected_queue(snapshot, expected):
    actual = {(row["experiment_id"], row["rollup_day"], row["rollup_family"]) for row in snapshot["queue"]}
    assert actual == expected, f"Expected rebuild queue {expected}; found {actual}"


def _scalar_analytics(fixture, start_ms, cases, stage):
    day_ms = start_ms // MS_PER_DAY * MS_PER_DAY
    results = []
    for view, metric, aggregation, expected in cases:
        body = _analytics_body(fixture["id"], day_ms, day_ms + MS_PER_DAY - 1, view, metric, aggregation)
        response = _analytics(fixture["workspace"], body)
        results.append({"request": body, "response": response, "expected": expected})
        evidence(f"{stage}-analytics", results)
        assert len(response) == 1 and math.isclose(
            response[0]["values"][aggregation], expected, rel_tol=1e-12, abs_tol=1e-12,
        ), (body, response, expected)


def _trace_metrics(count, latency):
    return [("TRACES", "trace_count", "COUNT", count), ("TRACES", "latency", "AVG", latency)]


def _seed_followup(test_context):
    client = test_context.user_client
    workspace = test_context.active_workspace
    cases = {}
    suffix = uuid4().hex[:12]
    for label in ("recent", "open", "eligible"):
        tags = {EXPERIMENT_KIND: EXPLICIT_KIND} if label == "recent" else None
        experiment_id = client.create_experiment(f"{PREFIX}-{label}-{suffix}", tags=tags)
        cases[label] = {"id": experiment_id, "workspace": workspace, "run": _run(client, experiment_id, label)}

    historical_ms = (time.time_ns() // NS_PER_MS // MS_PER_DAY - 3) * MS_PER_DAY + 10_800_000
    # Both recent traces must be in one day so the open trace defers trace metrics
    # for the completed trace's partition without deferring its separate span-cost family.
    now_ms = time.time_ns() // NS_PER_MS
    since_midnight = now_ms % MS_PER_DAY
    if since_midnight < 2_000:
        time.sleep((2_000 - since_midnight) / 1_000)
    recent_ms = time.time_ns() // NS_PER_MS - 2_000
    recent = cases["recent"]
    _complete_trace(client, recent["id"], recent["run"], recent_ms, 1000, "recent-complete")
    for label, start in (("recent", recent_ms + 1000), ("open", historical_ms)):
        fixture = cases[label]
        fixture["open"] = _open_trace(workspace, fixture["id"], fixture["run"], start, f"{label}-open")
        fixture["opened_ms"] = start
    eligible = cases["eligible"]
    eligible["trace"] = _complete_trace(
        client, eligible["id"], eligible["run"], historical_ms, 2000, "historical-initial"
    )
    eligible["assessment"] = mlflow.log_feedback(
        trace_id=eligible["trace"], name="late-score", value=0.25
    ).assessment_id
    assert client.get_experiment(recent["id"]).tags[EXPERIMENT_KIND] == EXPLICIT_KIND
    assert client.get_experiment(eligible["id"]).tags[EXPERIMENT_KIND] == INFERRED_KIND
    return cases, recent_ms, historical_ms


def check_maintenance(test_context):
    state = test_context.trace_rollups_state
    connection = state["database_connection"]
    fixtures, recent_ms, historical_ms = _seed_followup(test_context)
    ids = [fixture["id"] for fixture in fixtures.values()]
    assessment_partitions = set()
    eligible = fixtures["eligible"]
    deferred = (int(fixtures["open"]["id"]), utc_day(historical_ms), "trace_metric")

    before_day = _manual_job(test_context, "initial")
    initial = read_snapshot(connection, ids)
    _check_rollup_snapshot(initial, assessment_partitions, "initial", before_day=before_day)
    _expected_queue(initial, {deferred})
    _scalar_analytics(fixtures["recent"], recent_ms, [("TRACES", "trace_count", "COUNT", 2)], "recent")
    _scalar_analytics(fixtures["open"], historical_ms, [("TRACES", "trace_count", "COUNT", 1)], "open")

    mlflow.update_assessment(
        trace_id=eligible["trace"], assessment_id=eligible["assessment"],
        assessment=Feedback(name="late-score", value=0.75),
    )
    _complete_trace(
        test_context.user_client, eligible["id"], eligible["run"], historical_ms + 3_600_000,
        4000, "historical-late", tokens=(11, 5), costs=(0.04, 0.05),
    )
    dirty = read_snapshot(connection, ids)
    evidence("dirty-snapshot", dirty)
    assert _joined_rollups(dirty) == _joined_rollups(initial)
    _expected_queue(dirty, {deferred} | {
        (int(eligible["id"]), utc_day(historical_ms), family) for family in FAMILIES
    })
    expected = _trace_metrics(2, 3000) + [
        ("TRACES", "total_tokens", "SUM", 26),
        ("SPANS", "total_cost", "SUM", 0.12),
        ("ASSESSMENTS", "assessment_count", "COUNT", 1),
        ("ASSESSMENTS", "assessment_value", "AVG", 0.75),
    ]
    _scalar_analytics(eligible, historical_ms, expected, "dirty")

    before_day = _manual_job(test_context, "rebuilt")
    rebuilt = read_snapshot(connection, ids)
    _check_rollup_snapshot(rebuilt, assessment_partitions, "rebuilt", before_day=before_day)
    _expected_queue(rebuilt, {deferred})
    assert _joined_rollups(rebuilt, exclude={int(eligible["id"])}) == _joined_rollups(initial, exclude={int(eligible["id"])})
    _scalar_analytics(eligible, historical_ms, expected, "rebuilt")

    # The Job reports totals for the entire database. Check this run's partitions directly.
    before_day = _manual_job(test_context, "repeat")
    repeat_snapshot = read_snapshot(connection, ids)
    assert _joined_rollups(repeat_snapshot) == _joined_rollups(rebuilt)
    _expected_queue(repeat_snapshot, {deferred})
    _check_rollup_snapshot(repeat_snapshot, assessment_partitions, "repeat", before_day=before_day)
    _scalar_analytics(eligible, historical_ms, expected, "repeat")
    evidence("aging-handoff", {
        "cases": fixtures, "recent_ms": recent_ms, "historical_ms": historical_ms, "ids": ids,
        "next_eligible_run": _first_aging_occurrence(recent_ms).isoformat(),
    })
    aging_cases = {
        label: {key: fixtures[label][key] for key in ("id", "workspace", "open", "opened_ms")}
        for label in ("recent", "open")
    }
    aging_cases["eligible"] = {"id": eligible["id"]}
    return {"cases": aging_cases, "recent_ms": recent_ms, "historical_ms": historical_ms}


def _probe_value_conditions(values):
    return sql.SQL(" AND ").join(
        sql.SQL("{} IS NOT DISTINCT FROM %s").format(sql.Identifier(column)) for column in values
    )


def _set_routing_probe_rows(connection, changes, *, restore=False):
    conflicts = []
    with connection, connection.cursor() as cursor:
        for table, row_id, original, probe in changes:
            before, after = (probe, original) if restore else (original, probe)
            assignments = sql.SQL(", ").join(
                sql.SQL("{} = %s").format(sql.Identifier(column)) for column in after
            )
            cursor.execute(
                sql.SQL("UPDATE {} SET {} WHERE id = %s AND {}").format(
                    sql.Identifier(table), assignments, _probe_value_conditions(before)
                ),
                (*after.values(), row_id, *before.values()),
            )
            if cursor.rowcount != 1:
                message = f"{table} row {row_id} changed during the routing check"
                if not restore:
                    raise AssertionError(message)
                # A lost commit response may leave a row already restored.
                cursor.execute(
                    sql.SQL("SELECT 1 FROM {} WHERE id = %s AND {}").format(
                        sql.Identifier(table), _probe_value_conditions(original)
                    ),
                    (row_id, *original.values()),
                )
                if cursor.fetchone() is None:
                    conflicts.append(message)

    if conflicts:
        raise AssertionError("Could not restore routing probe rows: " + ", ".join(conflicts))


@contextmanager
def _routing_probe(state, snapshot, experiment_id, day, shift):
    probes = (
        ("trace_metric", "trace_count", {"sample_count": False}),
        ("trace_metric", "latency", {
            "sum_value": True,
            "min_value": False,
            "max_value": False,
            "p50_value": False,
            "p90_value": False,
            "p99_value": False,
        }),
        ("span_cost", "total_cost", {"sum_value": False}),
        ("assessment", "assessment_value", {"sum_value": True}),
    )
    changes = []
    for family, metric, columns in probes:
        for row in snapshot[family]:
            if (row["experiment_id"], row["rollup_day"], row["metric_name"]) != (experiment_id, day, metric):
                continue
            original = {column: row[column] for column in columns}
            probe = {
                column: value + shift * (row["sample_count"] if columns[column] else 1)
                for column, value in original.items() if value is not None
            }
            if probe:
                changes.append((FAMILIES[family][0], row["id"], {key: original[key] for key in probe}, probe))
    assert changes, f"No rollup rows to probe for experiment {experiment_id} on {day}"
    try:
        _set_routing_probe_rows(state["database_connection"], changes)
    except (InterfaceError, OperationalError):
        # A disconnect during commit can leave the probe applied.
        _restore_routing_probe(state, changes)
        raise
    try:
        yield
    finally:
        _restore_routing_probe(state, changes)


def _restore_routing_probe(state, changes):
    def restore():
        connection = state["database_connection"]
        try:
            _set_routing_probe_rows(connection, changes, restore=True)
        except (InterfaceError, OperationalError) as exc:
            if not is_rollup_database_unavailable(exc, connection):
                raise
            raise RollupDatabaseUnavailable("Lost the PostgreSQL connection while restoring routing probe rows") from None

    try:
        restore()
        return
    except RollupDatabaseUnavailable:
        pass

    @wait_until(
        description="restoring routing probe rows after reconnecting to PostgreSQL",
        timeout=ROUTING_PROBE_RESTORE_TIMEOUT_SECONDS,
        interval=2,
        retry_rules={RollupDatabaseUnavailable: None, **KUBERNETES_TRANSIENT_RETRY_RULES},
    )
    def reconnect_and_restore():
        state["reconnect_database"]()
        restore()
        return True

    reconnect_and_restore()


def _check_routing_response(workspace, body, expected, name):
    points = _analytics(workspace, body)
    evidence(f"routing-{name}", {"request": body, "response": points, "expected": expected})
    assert points and all(len(point["values"]) == 1 for point in points), (name, points)
    actual = sum(next(iter(point["values"].values())) for point in points)
    assert math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-12), (name, actual, expected)


def check_query_routing(state, dataset, snapshot):
    """Distinguish stored rollups from raw aggregation using the seeded experiment."""
    fixture = dataset["fixtures"][0]
    experiment_id = int(fixture["id"])
    start = dataset["first_ms"]
    end = start + MS_PER_DAY - 1
    day = utc_day(start)
    traces = [
        row for row in snapshot["traces"]
        if row["experiment_id"] == experiment_id and utc_day(row["timestamp_ms"]) == day
    ]
    latencies = sorted(row["execution_time_ms"] for row in traces)
    position = (len(latencies) - 1) * 0.95
    p95 = latencies[math.floor(position)] + (
        latencies[math.ceil(position)] - latencies[math.floor(position)]
    ) * (position - math.floor(position))
    cost = math.fsum(
        row["total_cost"] for row in snapshot["spans"]
        if row["experiment_id"] == experiment_id and row["total_cost"] is not None
        and utc_day(row["start_time_unix_nano"], 1_000_000_000) == day
    )
    assessments = [
        row["aggregate_value"] for row in snapshot["assessments"]
        if row["experiment_id"] == experiment_id and row["valid"]
        and utc_day(row["trace_timestamp_ms"]) == day and row["aggregate_value"] is not None
    ]
    cases = (
        ("eligible-count", "TRACES", "trace_count", "COUNT", len(traces), {}),
        ("hourly", "TRACES", "trace_count", "COUNT", len(traces), {"time_interval_seconds": 3600}),
        ("filter", "TRACES", "trace_count", "COUNT",
         sum(row["status"] == "ERROR" for row in traces), {"filters": ["trace.status = 'ERROR'"]}),
        ("p95", "TRACES", "latency", "PERCENTILE", p95,
         {"aggregations": [{"aggregation_type": "PERCENTILE", "percentile_value": 95}]}),
        ("eligible-cost", "SPANS", "total_cost", "SUM", cost, {}),
        ("eligible-assessment", "ASSESSMENTS", "assessment_value", "AVG",
         math.fsum(assessments) / len(assessments), {}),
    )
    shift = 10
    with _routing_probe(state, snapshot, experiment_id, day, shift):
        for name, view, metric, aggregation, expected, options in cases:
            body = _analytics_body(fixture["id"], start, end, view, metric, aggregation, **options)
            if name.startswith("eligible"):
                expected += shift
            _check_routing_response(fixture["workspace"], body, expected, name)


def verify_initial_rollups(test_context, dataset, scheduled_job):
    state = test_context.trace_rollups_state
    statistics, before_day = _job_details(state, scheduled_job, "scheduled")
    assert all(values["built"] > 0 and values["deferred"] == 0 for values in statistics.values())
    connection = state["database_connection"]
    snapshot = read_snapshot(connection, [fixture["id"] for fixture in dataset["fixtures"]])
    assert len(snapshot["traces"]) == sum(fixture["traces"] for fixture in dataset["fixtures"])
    assert len(snapshot["spans"]) == 2 * len(snapshot["traces"])
    assert len(snapshot["assessments"]) == len(snapshot["traces"])
    partitions = trace_partitions(snapshot["traces"])
    _check_rollup_snapshot(snapshot, partitions, "scheduled", before_day=before_day)
    _expected_queue(snapshot, set())
    analytics = _baseline_analytics(dataset["fixtures"], dataset["first_ms"], dataset["last_ms"])
    evidence("scheduled-analytics", analytics)
    _compare_analytics(dataset["analytics"], analytics)
    check_query_routing(state, dataset, snapshot)


def _scheduled_aging_job(state, occurrence):
    namespace = state["namespace"]
    cronjob = state["cronjob"]
    assert (cronjob.spec.schedule, cronjob.spec.time_zone) == DEFAULT_SCHEDULE
    wait_seconds = int(os.environ.get("RHOAI_TRACE_ROLLUP_AGING_WAIT_SECONDS", "180"))

    @wait_until(
        description=f"a successful naturally scheduled rollup Job at or after {occurrence.isoformat()}",
        timeout=wait_seconds + JOB_WAIT_TIMEOUT_SECONDS, interval=10, progress_interval=30,
    )
    def find_job():
        jobs = state["batch_api"].list_namespaced_job(
            namespace, label_selector=JOB_LABEL, _request_timeout=JOB_API_REQUEST_TIMEOUT_SECONDS,
        )
        matches = []
        for job in jobs.items:
            timestamp = (job.metadata.annotations or {}).get(SCHEDULED_TIMESTAMP)
            if not timestamp or not any(
                owner.uid == cronjob.metadata.uid and owner.kind == "CronJob" and owner.controller
                for owner in job.metadata.owner_references or []
            ):
                continue
            scheduled_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if scheduled_at >= occurrence and job.status and any(
                condition.type == "Complete" and condition.status == "True"
                for condition in job.status.conditions or []
            ):
                matches.append((scheduled_at, job.metadata.name))
        return min(matches)[1] if matches else None

    return find_job()


def _complete_open(fixture):
    path = f"{LEGACY_TRACES}/{fixture['open']}"
    workspace = fixture["workspace"]
    before = _request(workspace, "GET", f"{path}/info")["trace_info"]
    assert int(before["timestamp_ms"]) == fixture["opened_ms"]
    request = response = None
    after = before
    if before["status"] == "IN_PROGRESS":
        request = {"timestamp_ms": time.time_ns() // NS_PER_MS, "status": "OK"}
        response = _request(workspace, "PATCH", path, request)
        after = _request(workspace, "GET", f"{path}/info")["trace_info"]
    evidence(f"aging-completion-{fixture['id']}", {
        "before": before, "request": request, "response": response, "after": after,
    })
    assert after["request_id"] == fixture["open"]
    assert int(after["timestamp_ms"]) == fixture["opened_ms"]
    assert after["status"] == "OK" and int(after["execution_time_ms"]) > 0
    return int(after["execution_time_ms"])


def _first_aging_occurrence(recent_ms):
    earliest_ms = (recent_ms // MS_PER_DAY + 2) * MS_PER_DAY
    return datetime.fromtimestamp(earliest_ms // 1000, timezone.utc).replace(hour=2)


def _aging_baseline(snapshot, changing_experiments):
    return {
        "span_count": len(snapshot["spans"]),
        "trace_count": len(snapshot["traces"]),
        "unchanged_rollups": {
            family: _digest(sorted(json.dumps(row, sort_keys=True, default=str) for row in rows.values()))
            for family, rows in _joined_rollups(snapshot, exclude=changing_experiments).items()
        },
    }


def _check_scheduled_aging(state, aging, ids, recent_id, old_id):
    recent_ms, old_ms = aging["recent_ms"], aging["historical_ms"]
    recent_day = utc_day(recent_ms)
    occurrence = _first_aging_occurrence(recent_ms)
    assert datetime.now(timezone.utc) >= occurrence, (
        f"The first eligible default run is scheduled for {occurrence.isoformat()}"
    )
    name = _scheduled_aging_job(state, occurrence)
    _job_details(state, name, "aging-scheduled")
    before = read_snapshot(state["database_connection"], ids)
    evidence("aging-before-completion", before)
    _expected_queue(before, {
        (recent_id, recent_day, "trace_metric"),
        (old_id, utc_day(old_ms), "trace_metric"),
    })
    costs = rollup_keys(before, "span_cost")
    for metric, expected in (("input_cost", 0.01), ("output_cost", 0.02), ("total_cost", 0.03)):
        key = (recent_id, recent_day, metric, "global", None, None)
        assert math.isclose(costs[key]["sum_value"], expected, rel_tol=1e-12, abs_tol=1e-12)
    assert all(key[0] not in {recent_id, old_id} for key in rollup_keys(before, "trace_metric"))
    return _aging_baseline(before, {recent_id, old_id})


def check_aging(test_context, aging, *, save_checkpoint):
    state = test_context.trace_rollups_state
    cases = aging["cases"]
    ids = [fixture["id"] for fixture in cases.values()]
    recent, historical = cases["recent"], cases["open"]
    recent_id, old_id = int(recent["id"]), int(historical["id"])
    recent_ms, old_ms = aging["recent_ms"], aging["historical_ms"]
    if "before_completion" in aging:
        baseline = aging["before_completion"]
    else:
        baseline = _check_scheduled_aging(state, aging, ids, recent_id, old_id)
        # Once either trace is completed, the scheduled-run assertions can no longer be replayed.
        save_checkpoint({**aging, "before_completion": baseline})

    recent_duration = _complete_open(recent)
    old_duration = _complete_open(historical)
    before_day = _manual_job(test_context, "aging-completed")
    after = read_snapshot(state["database_connection"], ids)
    actual = _aging_baseline(after, {recent_id, old_id})
    assert actual == baseline, (
        f"Trace count, span count, or unrelated rollups changed during aging completion: "
        f"expected {baseline}, got {actual}"
    )
    _expected_queue(after, set())
    _check_rollup_snapshot(after, set(), "aging-final", before_day=before_day)
    _scalar_analytics(recent, recent_ms, _trace_metrics(2, (1000 + recent_duration) / 2) + [
        ("TRACES", "total_tokens", "SUM", 10),
        ("SPANS", "total_cost", "SUM", 0.03),
    ], "aging-recent")
    _scalar_analytics(historical, old_ms, _trace_metrics(1, old_duration), "aging-historical")
