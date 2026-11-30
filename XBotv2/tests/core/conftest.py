"""Core test fixtures — no built-in/Phase4 plugins loaded."""

import pytest
import xcore
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.permissions.impl.system import PermissionSystem
from XBotv2.permissions.api.models import PermissionPolicy
from XBotv2.tests.runtime import sandbox_executor
from XBotv2.agentloop.impl.context_builder import ContextBuilder
from XBotv2.llm.impl.mock import MockLLM


@pytest.fixture
def plugin_ctx():
    """Empty XCore plugin context."""
    return xcore.api.context.Context()


@pytest.fixture
def tool_registry():
    """Empty ToolRegistry."""
    return ToolRegistry()


@pytest.fixture
def permission_system():
    """Default PermissionSystem (ask on everything)."""
    return PermissionSystem(PermissionPolicy(default_decision="ask"))


@pytest.fixture
def sandbox_policy(temp_workspace):
    """SandboxExecutor with workspace."""
    return sandbox_executor(
        enabled=False,
        workspace_root=str(temp_workspace),
        data_root=str(temp_workspace / "data"),
    )


@pytest.fixture
def context_builder():
    """Fresh ContextBuilder."""
    return ContextBuilder()


@pytest.fixture
def mock_llm():
    """MockLLM with no responses (configure per test)."""
    return MockLLM(responses=[])
