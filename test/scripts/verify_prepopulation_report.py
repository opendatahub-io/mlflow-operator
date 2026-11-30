"""Require the live prepopulation testcase to pass before upgrading the fixture."""

import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def require_prepopulation_pass(report_dir: Path) -> None:
    reports = list(report_dir.rglob("xunit_report*.xml"))
    cases = [
        case
        for report in reports
        for case in ET.parse(report).iter("testcase")
        if (case.get("classname") or "").endswith(
            "test_trace_analytics_prepopulation.TestTraceAnalyticsPrepopulation"
        )
        and (case.get("name") or "").startswith(
            "test_trace_analytics_prepopulation_job["
        )
    ]
    if len(cases) != 1 or any(
        cases[0].find(tag) is not None for tag in ("skipped", "failure", "error")
    ):
        raise SystemExit(
            "Expected one passing live trace analytics prepopulation testcase; "
            f"found {len(cases)} matching testcase(s) in {len(reports)} report(s)"
        )
    print("Verified one passing live trace analytics prepopulation testcase")


if __name__ == "__main__":
    require_prepopulation_pass(Path(sys.argv[1]))
