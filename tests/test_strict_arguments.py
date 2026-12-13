"""Unknown tool arguments are refused, not silently dropped."""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from cronometer_mcp.server import mcp


@pytest.fixture
def probe():
    @mcp.tool(name="strict_args_probe")
    def _probe(a: int = 0) -> str:
        return f"a={a}"
    yield "strict_args_probe"
    mcp.remove_tool("strict_args_probe")


def test_known_arguments_pass(probe):
    assert not asyncio.run(mcp.call_tool(probe, {"a": 1})).is_error


def test_unknown_argument_is_refused(probe):
    with pytest.raises(ToolError, match="no argument bogus; its arguments are: a"):
        asyncio.run(mcp.call_tool(probe, {"a": 1, "bogus": 2}))
