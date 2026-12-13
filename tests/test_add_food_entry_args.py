"""add_food_entry chooses serving sizes by measure_id only."""

import asyncio
from unittest.mock import MagicMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from cronometer_mcp import server


@pytest.fixture
def client(monkeypatch):
    c = MagicMock()
    c.add_serving.return_value = {"serving_id": "X"}
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setattr(server, "_resolve_diary_group", lambda cl, g: (1, None))
    return c


def _call(**kw):
    return server.add_food_entry(food_source_id=7, date="2000-01-01", **kw)


def test_upstream_style_call_logs_grams(client):
    # Upstream callers send quantity == weight_grams with measure_id 0.
    _call(weight_grams=150, quantity=150, measure_id=0, food_id=1)
    kw = client.add_serving.call_args.kwargs
    assert (kw["grams"], kw["quantity"], kw["measure_id"]) == (150, None, None)


def test_quantity_of_a_measure(client):
    _call(quantity=1.5, measure_id=994709)
    kw = client.add_serving.call_args.kwargs
    assert (kw["grams"], kw["quantity"], kw["measure_id"]) == (None, 1.5, 994709)


def test_measure_by_name_is_refused():
    with pytest.raises(ToolError, match="no argument measure;"):
        asyncio.run(server.mcp.call_tool("add_food_entry", {
            "food_source_id": 7, "date": "2000-01-01", "quantity": 1.5, "measure": "tbsp"}))
