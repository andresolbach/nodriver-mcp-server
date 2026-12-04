"""Client-facing navigation and network tools against a loopback site."""

import re

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from capture_site import CaptureSite
from test_browser_behaviour import _FRAME_PAGE, _call_checked as _call, _run


@pytest.mark.slow
def test_find_and_click_the_named_control_then_inspect_its_request():
    async def scenario():
        with CaptureSite() as site:
            await _call("new_page", url=site.base + "/choices")
            await _call("evaluate_script", function="async () => (await fetch('/api/earlier')).text()")
            assert "/api/earlier" in await _call("list_network_requests", resource_types=["Fetch"])

            choices = await _call("find_elements", role="button", name="Load more")
            rows = [line for line in choices.splitlines() if "uid=" in line]
            assert len(rows) == 2, choices
            assert any("Invoices" in row for row in rows), choices
            orders = [row for row in rows if "Orders" in row]
            assert len(orders) == 1, choices
            uid = re.search(r"uid=(\S+)", orders[0]).group(1)

            marker = await _call("mark_network")
            await _call("click", uid=uid)
            confirmation = await _call("wait_for", text=["Loaded /api/orders"],
                                       timeout=10000, include_snapshot=False)
            assert 'Found text "Loaded /api/orders"' in confirmation, confirmation
            assert "uid=" not in confirmation, confirmation

            requests = await _call("list_network_requests", since=marker, resource_types=["Fetch"])
            assert "/api/earlier" not in requests and "/api/invoices" not in requests, requests
            assert "fixture-only" not in requests, requests
            match = re.search(r"\[(\d+)\] 200 GET /api/orders\b", requests)
            assert match, requests
            detail = await _call("get_network_request", reqid=int(match.group(1)))
            assert '{"path": "/api/orders"}' in detail, detail

            full = await _call("take_snapshot")
            assert len(choices) < len(full)

    _run(scenario)


@pytest.mark.slow
def test_find_in_a_frame_yields_an_actionable_document_scoped_uid():
    async def scenario():
        await _call("new_page", url=_FRAME_PAGE)
        outside = await _call("find_elements", role="textbox", name="InnerField", include_frames=False)
        assert "uid=" not in outside, outside

        match = await _call("find_elements", role="textbox", name="InnerField")
        field = re.search(r'uid=(\S+) textbox "InnerField"', match)
        assert field, match
        uid = field.group(1)
        await _call("find_elements", role="heading", name="Host")
        await _call("fill", uid=uid, value="From a search")
        value = await _call("evaluate_script", frame="1",
                            function="() => document.querySelector('[aria-label=InnerField]').value")
        assert "From a search" in value, value
        assert f'uid={uid} textbox "InnerField"' in await _call("take_snapshot")

        await _call("new_page", url=_FRAME_PAGE)
        with pytest.raises(ToolError, match=r"(?i)(unknown|stale) uid"):
            await _call("fill", uid=uid, value="Wrong tab")
        other_value = await _call("evaluate_script", frame="1",
                                  function="() => document.querySelector('[aria-label=InnerField]').value")
        assert "Wrong tab" not in other_value, other_value
        await _call("select_page", page_id=0)

        original = await _call("find_elements", role="textbox", name="InnerField")
        document_uid = re.search(r'uid=(\S+) textbox "InnerField"', original).group(1)
        await _call("navigate_page", url="data:text/html,<input aria-label='Replacement'>")
        with pytest.raises(ToolError, match=r"(?i)(unknown|stale) uid"):
            await _call("fill", uid=document_uid, value="Stale input")
        replacement = await _call("evaluate_script", function="() => document.querySelector('input').value")
        assert "Stale input" not in replacement, replacement

    _run(scenario)


@pytest.mark.slow
def test_marker_spans_navigation_and_stays_with_its_original_tab():
    async def scenario():
        with CaptureSite() as site:
            await _call("new_page", url=site.base + "/choices")
            marker = await _call("mark_network")
            await _call("evaluate_script", function="async () => (await fetch('/api/first')).text()")

            await _call("new_page", url=site.base + "/")
            await _call("evaluate_script", function="async () => (await fetch('/api/other-tab')).text()")
            with pytest.raises(ToolError, match=r"(?i)tab"):
                await _call("list_network_requests", since=marker)

            pages = await _call("list_pages")
            original = re.search(r"\[(\d+)\] " + re.escape(site.base + "/choices"), pages)
            assert original, pages
            await _call("select_page", page_id=int(original.group(1)))
            await _call("navigate_page", url=site.base + "/next")
            await _call("evaluate_script", function="async () => (await fetch('/api/second')).text()")

            rows = await _call("list_network_requests", since=marker, resource_types=["Fetch"])
            assert "/api/first" in rows and "/api/second" in rows, rows
            assert "/api/other-tab" not in rows, rows

    _run(scenario)
