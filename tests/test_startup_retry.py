"""A failed cold start may be replaced before any user operation begins."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nodriver.core import config as driver_config

from nodriver_mcp import server


@pytest.fixture
def launches(monkeypatch, tmp_path):
    instances = []
    profiles = []
    outcomes = []
    monkeypatch.setattr(server, "_browser", None)
    monkeypatch.setattr(server, "_selected_profile_dir", None)
    monkeypatch.setattr(server, "_connect_target", lambda: None)
    monkeypatch.setattr(server, "_ensure_startup_tab", AsyncMock())
    monkeypatch.setattr(server, "_auto_enable_network_collection", AsyncMock())
    monkeypatch.setenv("NODRIVER_BROWSER_PATH", str(tmp_path / "test-chrome"))

    def profile():
        path = tmp_path / f"uc_test_{len(profiles)}"
        path.mkdir()
        profiles.append(path)
        return str(path)

    monkeypatch.setattr(driver_config, "temp_profile_dir", profile)

    class Browser:
        def __init__(self, config):
            if instances:
                # The next attempt is allowed to start only after the actual
                # cleanup routine has reaped the process and removed its profile.
                previous = instances[-1]
                assert previous._process.returncode == 0
                assert not Path(previous.config.user_data_dir).exists()
            self.config = config
            self.outcome = outcomes[len(instances)]
            self.tabs = []
            self._process = SimpleNamespace(
                pid=100 + len(instances), returncode=None, terminate=lambda: None,
                kill=lambda: None, wait=self.wait,
            )
            self._http = SimpleNamespace(get=self.version)
            instances.append(self)

        async def start(self):
            assert self.config.host is None and self.config.port is None
            assert "--test-mutated" not in self.config.browser_args
            self.config.host = "127.0.0.1"
            self.config.port = 12300 + len(instances)
            self.config.add_argument("--test-mutated")
            if self.outcome == "success":
                return
            if self.outcome == "error":
                raise OSError("failed to launch executable")
            if self.outcome == "cancel":
                raise asyncio.CancelledError
            raise RuntimeError("Failed to connect to browser")

        async def version(self, _endpoint):
            if self.outcome == "attach_timeout":
                return {"webSocketDebuggerUrl": "ws://localhost/test"}
            await asyncio.Future()

        async def attach(self):
            await asyncio.Future()

        async def wait(self):
            if self.outcome != "unreaped":
                self._process.returncode = 0

    original = server._start_owned_browser

    async def start(config):
        return await original(config, grace_period=.01)

    monkeypatch.setattr(server.uc, "Browser", Browser)
    monkeypatch.setattr(server, "_start_owned_browser", start)
    return instances, outcomes, profiles


def test_timed_out_temporary_launch_restarts_with_a_fresh_config(launches, caplog):
    instances, outcomes, profiles = launches
    outcomes.extend(["timeout", "success"])
    browser = asyncio.run(server._get_browser())
    assert browser is instances[1]
    assert profiles[0] != profiles[1] and profiles[1].is_dir()
    assert "PID 100" in caplog.text and "Retrying once" in caplog.text


def test_retry_limit_preserves_the_second_failure(launches, caplog):
    instances, outcomes, profiles = launches
    outcomes.extend(["timeout", "timeout"])
    with pytest.raises(RuntimeError, match="PID 101 did not become ready"):
        asyncio.run(server._get_browser())
    assert len(instances) == 2 and not any(p.exists() for p in profiles)
    assert "PID 100" in caplog.text


def test_explicit_profile_is_preserved_and_never_relaunched(launches, tmp_path, monkeypatch):
    instances, outcomes, profiles = launches
    outcomes.append("timeout")
    (tmp_path / "keep").touch()
    monkeypatch.setenv("NODRIVER_USER_DATA_DIR", str(tmp_path))
    with pytest.raises(RuntimeError, match="PID 100 did not become ready"):
        asyncio.run(server._get_browser())
    assert len(instances) == 1 and not profiles and (tmp_path / "keep").exists()


@pytest.mark.parametrize(("outcome", "error"), [
    ("error", OSError), ("cancel", asyncio.CancelledError), ("unreaped", RuntimeError),
    ("attach_timeout", RuntimeError),
])
def test_other_failures_and_unconfirmed_cleanup_do_not_retry(launches, outcome, error):
    instances, outcomes, _ = launches
    outcomes.append(outcome)
    with pytest.raises(error) as caught:
        asyncio.run(server._get_browser())
    assert len(instances) == 1
    if outcome == "unreaped":
        assert "Could not confirm" in str(caught.value)
    if outcome == "attach_timeout":
        assert "exposed its debugging endpoint" in str(caught.value)


def test_external_attachment_failure_never_launches_an_owned_browser(launches, monkeypatch):
    instances, _, _ = launches
    attach = AsyncMock(side_effect=RuntimeError("attach failed"))
    monkeypatch.setattr(server.uc, "start", attach)
    monkeypatch.setattr(server, "_connect_target", lambda: ("127.0.0.1", 9222))
    with pytest.raises(RuntimeError, match="Could not attach"):
        asyncio.run(server._get_browser())
    attach.assert_awaited_once()
    assert not instances
