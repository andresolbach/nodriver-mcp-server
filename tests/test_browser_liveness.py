"""A stale tab must not destroy a healthy browser or its current document."""
import asyncio
from types import SimpleNamespace

import pytest

from nodriver_mcp import server
from test_browser_behaviour import _call, _run


def test_browser_liveness_does_not_depend_on_a_detached_tab():
    async def detached_tab(_):
        raise RuntimeError("Session with given id not found")

    async def healthy_browser(_):
        return []

    browser = SimpleNamespace(
        tabs=[SimpleNamespace(send=detached_tab)], connection=None, send=healthy_browser,
    )
    assert asyncio.run(server._browser_alive(browser))


def test_browser_liveness_detects_a_closed_browser_connection():
    async def closed(_):
        raise ConnectionError("Connection closed")

    browser = SimpleNamespace(send=closed)
    assert not asyncio.run(server._browser_alive(browser))


@pytest.mark.parametrize("restored", [False, True])
def test_startup_handles_missing_or_pending_page_targets(restored):
    page = object()
    browser = SimpleNamespace(tabs=[])
    opened = []

    async def refresh():
        if restored:
            browser.tabs = [page]

    async def open_page(url, new_tab):
        opened.append((url, new_tab))
        return page

    browser.update_targets = refresh
    browser.get = open_page
    assert asyncio.run(server._ensure_startup_tab(browser, timeout=0)) is page
    assert opened == ([] if restored else [("about:blank", True)])


@pytest.mark.slow
def test_stale_blank_target_does_not_overwrite_an_open_page(tmp_path):
    urls = []
    for name in ("first", "second"):
        page = tmp_path / f"{name}.html"
        page.write_text(f"<title>{name}</title><h1>{name}</h1>", encoding="utf-8")
        urls.append(page.as_uri())

    async def scenario():
        await _call("new_page", url=urls[0])
        browser = await server._get_browser()
        first = browser.tabs[0]
        assert await server._evaluate_value(first, "location.href") == urls[0]
        # Deterministically reproduce a delayed TargetInfo update after a
        # successful navigation, as seen on the slower CI browser runner.
        first.target.url = "about:blank"
        await _call("new_page", url=urls[1])
        await browser.update_targets()
        assert sorted(t.url for t in browser.tabs) == sorted(urls)

    _run(scenario)

@pytest.mark.slow
def test_slow_debug_endpoint_recovers_on_original_chrome(tmp_path, monkeypatch):
    from nodriver.core.browser import HTTPApi

    original = HTTPApi.get
    endpoints = []

    async def delayed(self, endpoint):
        if endpoint == "version":
            endpoints.append((self.host, self.port))
            if len(endpoints) <= 6:
                raise ConnectionRefusedError("simulated slow Chrome startup")
        return await original(self, endpoint)

    monkeypatch.setattr(HTTPApi, "get", delayed)
    monkeypatch.setenv("NODRIVER_USER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NODRIVER_HEADLESS", "true")

    async def scenario():
        try:
            browser = await server._get_browser()
            assert len(endpoints) >= 7 and len(set(endpoints)) == 1
            assert await server._browser_alive(browser)
        finally:
            await server._stop_browser()

    asyncio.run(scenario())


def test_exited_chrome_reports_exit_code_and_preserves_profile(tmp_path, monkeypatch):
    sentinel = tmp_path / "existing-data"
    sentinel.write_text("keep")

    class ExitedBrowser:
        def __init__(self, config):
            self.config = config
            self.tabs = []
            self._process = SimpleNamespace(pid=42, returncode=17)

        async def start(self):
            raise Exception("Failed to connect to browser")

    monkeypatch.setattr(server.uc, "Browser", ExitedBrowser)
    with pytest.raises(RuntimeError, match="PID 42 exited during startup .code 17"):
        asyncio.run(server._start_owned_browser(server.uc.Config(user_data_dir=str(tmp_path))))
    assert sentinel.read_text() == "keep"


@pytest.mark.parametrize("cancel", [True, False])
def test_unready_chrome_is_reaped_on_cancel_or_timeout(tmp_path, monkeypatch, cancel):
    from unittest.mock import AsyncMock, Mock

    probing = asyncio.Event()
    process = SimpleNamespace(pid=43, returncode=None, terminate=Mock(), kill=Mock(), wait=AsyncMock())

    async def stalled(endpoint):
        probing.set()
        await asyncio.Future()

    class UnreadyBrowser:
        def __init__(self, config):
            self.config = config
            self.tabs = []
            self._process = process
            self._http = SimpleNamespace(get=stalled)

        async def start(self):
            raise Exception("Failed to connect to browser")

    monkeypatch.setattr(server.uc, "Browser", UnreadyBrowser)
    sentinel = tmp_path / "existing-data"
    sentinel.write_text("keep")

    async def scenario():
        task = asyncio.create_task(server._start_owned_browser(
            server.uc.Config(user_data_dir=str(tmp_path)), grace_period=10 if cancel else .05,
        ))
        await asyncio.wait_for(probing.wait(), timeout=1)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeError, match="PID 43 did not become ready"):
                await task

    asyncio.run(scenario())
    process.terminate.assert_called_once()
    process.wait.assert_awaited_once()
    assert sentinel.read_text() == "keep"


def test_startup_failure_reaches_the_mcp_client(monkeypatch):
    from nodriver_mcp import multiplexer

    async def unavailable():
        raise server._ChromeStartupTimeout("Chrome did not expose its debugging endpoint.")

    monkeypatch.setattr(server, "_get_browser", unavailable)
    result = asyncio.run(multiplexer.call_tool("list_pages", {}))
    assert result.is_error
    assert "debugging endpoint" in multiplexer._text(result)
