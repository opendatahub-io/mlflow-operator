from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "outcome", ["passed", "skipped", "failure", "error", "absent", "duplicate"]
)
def test_requires_the_live_job_to_pass(tmp_path, outcome):
    case = (
        '<testcase classname="tests.test_trace_analytics_prepopulation.TestTraceAnalyticsPrepopulation" '
        'name="test_trace_analytics_prepopulation_job[fixture]">'
        + (f"<{outcome}/>" if outcome in {"skipped", "failure", "error"} else "")
        + "</testcase>"
    )
    if outcome != "absent":
        (tmp_path / "xunit_report_file.xml").write_text(
            f"<testsuites><testsuite>{case * (2 if outcome == 'duplicate' else 1)}</testsuite></testsuites>"
        )
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("verify_prepopulation_report.py")),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == (outcome == "passed"), (
        result.stdout + result.stderr
    )
