"""Passive per-tab network windows, including mixed-tab history and eviction."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nodriver.cdp.network as cdp_net
import pytest

from nodriver_mcp import server


@pytest.fixture
def tabs(monkeypatch):
    for name in ("_network_requests", "_preserved_network_requests",
                 "_console_messages", "_preserved_console_messages"):
        monkeypatch.setattr(server, name, [])
    for name in ("_network_markers", "_marked_tab_counts", "_extra_info_pending"):
        monkeypatch.setattr(server, name, {})
    for name in ("_network_handler_targets", "_network_collection_enabled_tabs"):
        monkeypatch.setattr(server, name, set())
    monkeypatch.setattr(server, "_request_counter", 0)
    selected = AsyncMock()
    monkeypatch.setattr(server, "_active_tab", selected)

    def select(target="a"):
        handlers = {}
        tab = SimpleNamespace(
            target=SimpleNamespace(target_id=target, url="https://app.test/"),
            target_id=target, session_id=target + "-session", handlers=handlers,
            add_handler=handlers.__setitem__, send=AsyncMock(),
        )
        selected.return_value = tab
        return tab

    return select, selected


def record(target, url, kind="Fetch"):
    server._append_network_request(target, {
        "id": "test", "method": "GET", "status": 200, "type": kind, "url": url,
    })


def test_marker_bounds_output_and_reports_filtered_retention(tabs):
    select, _ = tabs
    select()
    record("a", "https://app.test/old")
    mark = asyncio.run(server.mark_network())
    for _ in range(1000):
        record("a", "https://app.test/evicted")
    for i in range(22):
        record("a", f"https://app.test/api/{i}?private")
    record("a", "https://user:pass@cdn.test/style.css?secret#fragment", "Stylesheet")
    record("b", "https://app.test/other")

    result = asyncio.run(server.list_network_requests(since=mark, url_filter="/api/"))
    assert "[1001] 200 GET /api/0" in result and "GET /api/20" not in result
    assert "More: page_idx=1" in result and "20 of 22" in result
    assert "Incomplete: 24 request(s)" in result
    assert "private" not in result
    page2 = asyncio.run(server.list_network_requests(since=mark, url_filter="/api/", page_idx=1))
    assert "/api/20" in page2 and "/api/21" in page2 and "More:" not in page2
    style = asyncio.run(server.list_network_requests(since=mark, resource_types=["Stylesheet"]))
    assert "GET //cdn.test/style.css" in style
    assert all(secret not in style for secret in ("user:pass", "secret", "fragment"))

    # One opaque token can be queried with different filters without consuming it.
    # The unmarked listing keeps full URLs, and can still include other tabs.
    old_style = asyncio.run(server.list_network_requests(resource_types=["Stylesheet"]))
    assert "style.css?secret#fragment" in old_style and "(Stylesheet)" in old_style
    assert "other" not in asyncio.run(server.list_network_requests(since=mark, page_size=1100))


def test_markers_are_tab_bound_and_signal_expiration(tabs, monkeypatch):
    select, active = tabs
    monkeypatch.setattr(server, "_NETWORK_MARKER_LIMIT", 2)
    a = select()
    first = asyncio.run(server.mark_network())
    select("b")
    with pytest.raises(server.ToolFailure, match="different tab"):
        asyncio.run(server.list_network_requests(since=first))
    asyncio.run(server.mark_network())
    asyncio.run(server.mark_network())
    assert "a" not in server._marked_tab_counts
    active.return_value = a
    with pytest.raises(server.ToolFailure, match="expired"):
        asyncio.run(server.list_network_requests(since=first))
    with pytest.raises(server.ToolFailure, match="Unknown"):
        asyncio.run(server.list_network_requests(since="unknown"))


def test_response_belongs_to_original_tab_across_navigation(tabs):
    select, active = tabs

    async def scenario():
        a = select()
        mark = await server.mark_network()
        b = select("b")
        await server.mark_network()
        for tab in (a, b):
            event = SimpleNamespace(
                request_id="same", timestamp=1, type_="Fetch",
                request=SimpleNamespace(url=f"https://app.test/{tab.target_id}", method="GET"),
            )
            await tab.handlers[cdp_net.RequestWillBeSent](event)
        server._preserve_on_navigation()
        for tab, status in ((b, 404), (a, 201)):
            await tab.handlers[cdp_net.ResponseReceived](SimpleNamespace(
                request_id="same", response=SimpleNamespace(status=status),
            ))
        active.return_value = a
        assert await server.list_network_requests(since=mark) == "Network requests (1 of 1):\n  [0] 201 GET /a"
        # Older navigation batches eventually expire even when under the 1000-record cap.
        for i in range(3):
            record("b", f"https://app.test/b/{i}")
            server._preserve_on_navigation()
        assert "Incomplete: 1 request(s)" in await server.list_network_requests(since=mark)

    asyncio.run(scenario())


def test_compact_paths_hide_non_network_payloads():
    assert server._compact_request_path("data:text/html,private", "") == "data:"
    assert server._compact_request_path("blob:https://app.test/private", "") == "blob:"


@pytest.mark.parametrize("post", ["original body", None, "A" * 100_001], ids=["captured", "missing", "partial"])
def test_redirect_hop_never_reads_bodies_from_reused_id(tabs, tmp_path, post):
    select, _ = tabs

    async def scenario():
        tab = select()
        await server.mark_network()
        for path, body in (("/first", post), ("/final", "unrelated final body")):
            await tab.handlers[cdp_net.RequestWillBeSent](SimpleNamespace(
                request_id="reused", timestamp=1, type_="Fetch",
                request=SimpleNamespace(url=f"https://app.test{path}", method="POST", post_data=body),
                redirect_response=SimpleNamespace(status=307, headers={"Location": "/final"})
                if path == "/final" else None,
            ))
        tab.send.reset_mock()
        details = await server.get_network_request(reqid=0)
        assert "Status: 307" in details and "Redirected to: https://app.test/final" in details
        assert "Response body unavailable" in details and "unrelated final body" not in details
        if post:
            assert post[:20] in details

        request_file = tmp_path / "request.txt"
        response_file = tmp_path / "response.txt"
        details = await server.get_network_request(
            reqid=0, request_file_path=str(request_file), response_file_path=str(response_file)
        )
        if post == "original body":
            assert request_file.read_text() == post
        else:
            assert "Request file not written" in details and not request_file.exists()
        assert "Response file not written" in details and not response_file.exists()
        tab.send.assert_not_awaited()

    asyncio.run(scenario())


def test_detail_and_saved_copy_use_original_tab_after_selection(tabs, monkeypatch, tmp_path):
    select, _ = tabs

    async def scenario():
        a = select()
        await server.mark_network()
        record("a", "https://app.test/first")
        b = select("b")
        await server.mark_network()
        record("b", "https://app.test/second")
        browser = SimpleNamespace(tabs=[a, b])
        monkeypatch.setattr(server, "_get_browser", AsyncMock(return_value=browser))
        a.send = AsyncMock(side_effect=["", ("first-body", False)])
        b.send.reset_mock()
        assert "first-body" in await server.get_network_request(reqid=0)
        b.send.assert_not_awaited()

        copy = tmp_path / "response.txt"
        copy.write_text("first-copy")
        server._link_captured_body("a", "test", str(copy))
        browser.tabs = [b]
        assert "first-copy" in await server.get_network_request(reqid=0)
        assert "captured_file" not in server._network_requests[1]
        b.send.assert_not_awaited()

    asyncio.run(scenario())
