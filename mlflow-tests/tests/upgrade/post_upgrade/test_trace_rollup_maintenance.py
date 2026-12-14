"""Trace-rollup maintenance checks against the running OpenShift deployment."""

import pytest

from ..phase_base import UpgradePhaseBase
from ..trace_rollups import requires_openshift_upgrade, requires_postgres, verify_rollup_maintenance


@pytest.mark.post_upgrade
@requires_postgres
@requires_openshift_upgrade
class TestTraceRollupMaintenance(UpgradePhaseBase):
    def test_trace_rollup_maintenance(self) -> None:
        verify_rollup_maintenance(self.test_context)
