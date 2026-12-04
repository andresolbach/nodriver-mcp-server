"""Public MCP catalogs, without launching Chrome."""

import asyncio

import pytest
from mcp.types import CallToolResult, TextContent

from nodriver_mcp import multiplexer as mux


@pytest.mark.parametrize("setting", ["", "  ", "all", "ALL"])
def test_full_catalog_is_the_default(setting):
    assert mux._select_tools(setting) is None


@pytest.mark.parametrize("setting", ["netwrok", "all,network", "network,", ",", "network,unknown"])
def test_invalid_catalog_points_to_the_setting(setting):
    with pytest.raises(ValueError, match="NODRIVER_TOOL_GROUPS=.*navigation,network"):
        mux._select_tools(setting)


@pytest.mark.parametrize("setting", ["navigation", "network", "navigation,network"])
def test_discovery_matches_selected_groups_and_stays_stable(monkeypatch, setting):
    enabled = mux._select_tools(setting)
    monkeypatch.setattr(mux, "_ENABLED_TOOLS", enabled)
    monkeypatch.setenv("NODRIVER_TOOL_GROUPS", "all")  # already initialized
    names = {t.name for t in asyncio.run(mux.list_tools())}
    assert names == enabled
    assert {"new_page", "select_page", "shutdown_browser"} <= names
    for tool in ("find_elements", "click", "fill"):
        assert (tool in names) == ("navigation" in setting)
    assert ("mark_network" in names) == ("network" in setting)
    assert names.isdisjoint({"evaluate_script", "set_browser_flags", "browser_status"})
    tips = mux._instructions()
    assert ("find_elements" in tips) == ("navigation" in setting)
    assert ("mark_network" in tips) == ("network" in setting)


def test_combining_groups_deduplicates_names():
    assert mux._select_tools(" NAVIGATION, network, navigation ") == (
        mux._select_tools("navigation") | mux._select_tools("network")
    )


def test_excluded_tool_is_rejected_before_browser_selection(monkeypatch):
    monkeypatch.setattr(mux, "_ENABLED_TOOLS", mux._select_tools("network"))
    result = asyncio.run(mux.call_tool("click", {"browser": "not a valid name"}))
    assert result.is_error and "tools/list" in mux._text(result)


def test_included_tool_routes_to_the_existing_handler(monkeypatch):
    monkeypatch.setattr(mux, "_ENABLED_TOOLS", mux._select_tools("network"))
    seen = []

    async def record(name, arguments):
        seen.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text="known tab")])

    monkeypatch.setattr(mux, "_call_local", record)
    result = asyncio.run(mux.call_tool("list_pages", {"browser": "default"}))
    assert not result.is_error and seen == [("list_pages", {})]
