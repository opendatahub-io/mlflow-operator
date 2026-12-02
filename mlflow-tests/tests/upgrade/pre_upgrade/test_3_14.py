"""MCP server registry and RHOAI trace-rollup upgrade coverage.

Upstream MLflow (mlflow/mlflow) released the MCP server registry in 3.15,
but OpenDataHub backported it into the 3.14 MLflow image it ships (see
config/component_metadata.yaml). This file is gated at 3.14 so this
coverage actually runs; rename once mlflow-operator rebases onto
upstream MLflow 3.15+.
"""

import logging
from typing import ClassVar

import mlflow
import pytest

from ..actions import (
    make_upgrade_state_action,
    action_ensure_upgrade_mcp_server,
    action_tag_upgrade_mcp_server,
    action_create_upgrade_mcp_access_endpoint,
)
from ...shared import TestData, TestStep
from ..shared.upgrade_state_3_15 import MCP_SERVER_STATE
from ..phase_base import UpgradePhaseBase
from ..trace_rollups import requires_openshift_upgrade, requires_postgres, seed_rollups
from ..utils import get_upgrade_test_workspace
from ..validations import validate_upgrade_mcp_servers

logger = logging.getLogger(__name__)
UPGRADE_TEST_WORKSPACE = get_upgrade_test_workspace()


@pytest.mark.pre_upgrade
class TestMLflow315PreUpgrade(UpgradePhaseBase):
    test_scenarios: ClassVar[list[TestData]] = [
        TestData(
            test_name="Seed static MCP server",
            workspace_to_use=UPGRADE_TEST_WORKSPACE,
            test_steps=[
                TestStep(
                    action_func=make_upgrade_state_action(
                        "action_select_mcp_server_state",
                        case=MCP_SERVER_STATE,
                        current_mcp_server=MCP_SERVER_STATE,
                    )
                ),
                TestStep(action_func=action_ensure_upgrade_mcp_server),
                TestStep(action_func=action_tag_upgrade_mcp_server),
                TestStep(action_func=action_create_upgrade_mcp_access_endpoint),
                TestStep(validate_func=validate_upgrade_mcp_servers),
            ],
        ),
    ]

    @pytest.mark.parametrize("test_data", test_scenarios, ids=lambda x: x.test_name)
    def test_pre_upgrade_scenario(self, test_data: TestData) -> None:
        logger.info("=" * 80)
        logger.info(f"Starting test: {test_data.test_name}")
        logger.info(f"Workspace: {test_data.workspace_to_use}")
        logger.info("=" * 80)

        self.reset_upgrade_state()

        if test_data.workspace_to_use:
            self.test_context.active_workspace = test_data.workspace_to_use
            mlflow.set_workspace(self.test_context.active_workspace)
            logger.info(f"Set active workspace to: {test_data.workspace_to_use}")

        self._execute_test_steps(test_data=test_data)

        logger.info(f"Test PASSED: {test_data.test_name}")

    @requires_postgres
    @requires_openshift_upgrade
    def test_trace_rollup_openshift_upgrade(self) -> None:
        seed_rollups(self.test_context, source_gate="3.14")
