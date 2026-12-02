"""Compare stored PostgreSQL rollups against raw trace, span, and assessment data."""

import math
from collections import defaultdict
from datetime import date, datetime, timezone

from psycopg2.extras import RealDictCursor

FAMILIES = {
    "trace_metric": (
        "sql_trace_metric_daily_rollups",
        ("metric_name", "grouping_set", "trace_status"),
    ),
    "span_cost": (
        "sql_span_cost_daily_rollups",
        ("metric_name", "grouping_set", "model_name", "model_provider"),
    ),
    "assessment": (
        "sql_assessment_daily_rollups",
        ("metric_name", "grouping_set"),
    ),
}
TRACE_METRICS = {
    "trace_count": None,
    "latency": "execution_time_ms",
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "total_tokens": "total_tokens",
    "cache_read_input_tokens": "cache_read_input_tokens",
    "cache_creation_input_tokens": "cache_creation_input_tokens",
}
COST_METRICS = ("input_cost", "output_cost", "total_cost")
QUERIES = {
    "traces": "SELECT experiment_id, request_id, timestamp_ms, status, execution_time_ms, "
    "input_tokens, output_tokens, total_tokens, cache_read_input_tokens, "
    "cache_creation_input_tokens FROM trace_info",
    "spans": "SELECT experiment_id, trace_id, start_time_unix_nano, model_name, "
    "model_provider, input_cost, output_cost, total_cost FROM spans",
    "assessments": "SELECT experiment_id, trace_id, trace_timestamp_ms, valid, aggregate_value "
    "FROM assessments",
    "queue": "SELECT experiment_id, rollup_day, rollup_family FROM sql_trace_rollup_rebuild_queue",
    **{family: f"SELECT * FROM {table}" for family, (table, _) in FAMILIES.items()},
}
TOLERANCE = 1e-12


def read_snapshot(connection, experiment_ids) -> dict[str, list[dict]]:
    """Read the fixture's raw data, summaries and queue at one PostgreSQL snapshot."""
    with connection, connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        snapshot = {}
        ids = list(map(int, experiment_ids))
        for name, query in QUERIES.items():
            cursor.execute(f"{query} WHERE experiment_id = ANY(%s)", (ids,))
            rows = cursor.fetchall()
            if name == "queue" or name in FAMILIES:
                for row in rows:
                    row["rollup_day"] = row["rollup_day"].isoformat()
            snapshot[name] = rows
        return snapshot


def utc_day(timestamp, divisor=1000) -> str:
    return datetime.fromtimestamp(timestamp // divisor, timezone.utc).date().isoformat()


def _partition(row, time_column, divisor=1000):
    return row["experiment_id"], utc_day(row[time_column], divisor)


def _percentile(sorted_values, fraction):
    position = (len(sorted_values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (position - lower)


def _aggregates(values, *, count_only=False, percentiles=False):
    present = sorted(value for value in values if value is not None)
    numeric = present if not count_only else []
    aggregates = {
        "sample_count": len(present),
        "sum_value": math.fsum(numeric) if numeric else None,
        "min_value": numeric[0] if numeric else None,
        "max_value": numeric[-1] if numeric else None,
    }
    if percentiles:
        for field, fraction in (("p50_value", 0.5), ("p90_value", 0.9), ("p99_value", 0.99)):
            aggregates[field] = _percentile(numeric, fraction) if numeric else None
    return aggregates


def _trace_rows(traces: list[dict], before_day: date) -> dict:
    partitions = defaultdict(list)
    for row in traces:
        partitions[_partition(row, "timestamp_ms")].append(row)
    expected = {}
    for key, rows in partitions.items():
        if key[1] >= before_day.isoformat() or any(row["status"] == "IN_PROGRESS" for row in rows):
            continue
        by_status = defaultdict(list)
        for row in rows:
            if row["status"] is not None:
                by_status[row["status"]].append(row)
        groups = [("global", None, rows)]
        groups.extend(("status", status, matching) for status, matching in by_status.items())
        for grouping, status, members in groups:
            for metric, column in TRACE_METRICS.items():
                values = [row[column] for row in members] if column else [1] * len(members)
                expected[(*key, metric, grouping, status)] = _aggregates(
                    values, count_only=column is None, percentiles=True
                )
    return expected


def _span_rows(spans: list[dict], before_day: date) -> dict:
    groups = defaultdict(list)
    for row in spans:
        partition = _partition(row, "start_time_unix_nano", 1_000_000_000)
        if partition[1] >= before_day.isoformat():
            continue
        model, provider = row["model_name"], row["model_provider"]
        groups[(*partition, "global", None, None)].append(row)
        if model is not None:
            groups[(*partition, "model", model, None)].append(row)
        if provider is not None:
            groups[(*partition, "provider", None, provider)].append(row)
        if model is not None and provider is not None:
            groups[(*partition, "model_provider", model, provider)].append(row)
    expected = {}
    for (*partition, grouping, model, provider), rows in groups.items():
        for metric in COST_METRICS:
            values = [row[metric] for row in rows]
            if any(value is not None for value in values):
                expected[(*partition, metric, grouping, model, provider)] = _aggregates(values)
    return expected


def _assessment_rows(assessments: list[dict], before_day: date, bootstrap_partitions: set) -> dict:
    partitions = defaultdict(list)
    for row in assessments:
        partition = _partition(row, "trace_timestamp_ms")
        if row["valid"]:
            partitions[partition].append(row)
    expected = {}
    for partition in bootstrap_partitions | partitions.keys():
        if partition[1] >= before_day.isoformat():
            continue
        rows = partitions[partition]
        expected[(*partition, "assessment_count", "global")] = _aggregates(
            [1] * len(rows), count_only=True
        )
        expected[(*partition, "assessment_value", "global")] = _aggregates(
            [row["aggregate_value"] for row in rows]
        )
    return expected


def rollup_keys(snapshot: dict, family: str) -> dict:
    _, columns = FAMILIES[family]
    rows = {}
    for row in snapshot[family]:
        key = tuple(row[column] for column in ("experiment_id", "rollup_day", *columns))
        assert key not in rows, f"Duplicate {family} row {key}"
        rows[key] = row
    return rows


def compare_rollups(snapshot: dict, *, before_day: date, assessment_partitions: set) -> dict:
    expected = {
        "trace_metric": _trace_rows(snapshot["traces"], before_day),
        "span_cost": _span_rows(snapshot["spans"], before_day),
        "assessment": _assessment_rows(snapshot["assessments"], before_day, assessment_partitions),
    }
    report = {}
    for family, wanted in expected.items():
        observed = rollup_keys(snapshot, family)
        assert observed.keys() == wanted.keys(), (
            f"{family} missing keys {wanted.keys() - observed.keys()}, "
            f"extra keys {observed.keys() - wanted.keys()}"
        )
        fields = 0
        for key, values in wanted.items():
            for name, value in values.items():
                actual = observed[key][name]
                if value is None or actual is None or name == "sample_count":
                    equal = actual == value
                else:
                    equal = math.isclose(actual, value, rel_tol=TOLERANCE, abs_tol=TOLERANCE)
                assert equal, f"{family} {key} {name}: expected {value!r}, got {actual!r}"
                fields += 1
        report[family] = {"rows": len(observed), "fields": fields}
    return report


def trace_partitions(traces: list[dict]) -> set:
    return {_partition(row, "timestamp_ms") for row in traces}
