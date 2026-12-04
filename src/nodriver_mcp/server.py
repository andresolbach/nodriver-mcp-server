"""
nodriver-mcp: An undetected Chrome automation MCP server.

Uses nodriver (successor of undetected-chromedriver) as the browser backend,
providing the same MCP tool interface as chrome-devtools-mcp but without
exposing CDP/WebDriver fingerprints that get detected by anti-bot systems.
"""

import asyncio
import base64
import importlib.util
import inspect
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, NamedTuple

import nodriver as uc
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("nodriver-mcp")


# ---------------------------------------------------------------------------
# Global browser state
# ---------------------------------------------------------------------------
_browser: uc.Browser | None = None
_browser_lock = asyncio.Lock()

# Chrome profile (user-data-dir) selection.
# Default None -> ephemeral temp profile that nodriver creates and auto-deletes,
# so multiple nodriver instances (Claude Desktop, Claude Code, VS Code, ...) can
# run at the same time without ever colliding on a shared profile. Selectable at
# runtime via use_profile()/use_temp_profile(); NODRIVER_USER_DATA_DIR still
# works as an explicit persistent override.
_selected_profile_dir: str | None = None
_selected_profile_name: str | None = None
_STATE_DIR = os.environ.get("NODRIVER_STATE_DIR") or os.path.join(os.path.expanduser("~"), ".nodriver-mcp")
_PROFILES_DIR = os.path.join(_STATE_DIR, "profiles")
# Runtime overrides for the clean-launch flags (None -> use the env-var default).
_enable_translate: bool | None = None
_enable_extensions: bool | None = None
# Arbitrary extra Chrome launch flags set at runtime via set_browser_flags.
_extra_browser_args: list[str] = []
# Unpacked extension directories to load at launch (manage_extensions).
_loaded_extensions: list[str] = []

# When set, attach to a Chrome that is already running on this host/port instead
# of launching one. Selected at runtime via use_running_browser(), or up front
# with NODRIVER_BROWSER_URL. Chrome locks its user-data-dir, so the profile
# holding a user's real logins can only be driven by attaching to it.
_connect_host: str | None = None
_connect_port: int | None = None
# Set once the user switches back to a self-launched browser, so that choice
# also overrides NODRIVER_BROWSER_URL rather than being undone by it.
_connect_disabled: bool = False


def _connect_target() -> tuple[str, int] | None:
    """Host and port of a running browser to attach to, or None to launch one."""
    if _connect_host is not None and _connect_port is not None:
        return _connect_host, _connect_port
    if _connect_disabled:
        return None
    url = os.environ.get("NODRIVER_BROWSER_URL", "").strip()
    if not url:
        return None
    from urllib.parse import urlparse

    parsed = urlparse(url if "//" in url else f"http://{url}")
    if parsed.hostname and parsed.port:
        return parsed.hostname, parsed.port
    logger.warning(
        "NODRIVER_BROWSER_URL=%r has no host:port; launching a browser instead", url
    )
    return None

# URLs that count as "this tab is empty, reuse it instead of opening another".
_BLANK_URLS = frozenset({
    "", "about:blank", "chrome://newtab", "chrome://new-tab-page",
    "chrome://newtab/", "chrome://new-tab-page/",
})


def _is_blank_url(url: str | None) -> bool:
    """Whether a tab holds nothing worth keeping (startup tab / empty tab)."""
    return (url or "").strip() in _BLANK_URLS


# Targets that currently run with touch emulation on. Dispatching mouse events
# through the CDP Input domain can take such a renderer down (the websocket
# dies with "Connection closed" and the tab is gone), so click() uses the
# scripted fallback there instead. Kept in sync by _apply_emulation /
# _reset_emulation.
_touch_emulated_targets: set[str] = set()
# Mobile flag and the last user-agent override sent, per target. emulate()
# documents its parameters as independent, and CDP does not read back: every
# set_device_metrics_override / set_user_agent_override replaces the whole
# override. Without remembering what is currently applied, a viewport-only call
# silently switches touch and mobile off, and a user_agent-only call blanks the
# client hints to an empty brands list — a combination no real Chrome emits, and
# the exact inconsistency bot detectors look for.
_mobile_emulated_targets: set[str] = set()
_ua_override_state: dict[str, dict[str, Any]] = {}

# Upper bound for a single click step, so a wedged page can never hang the call.
_CLICK_TIMEOUT_S = 10.0


def _target_key(tab: uc.Tab) -> str:
    """Stable identity of a tab's CDP target ("" if it has none yet)."""
    return str(tab.target.target_id) if tab.target else ""


def _feature_enabled(override: bool | None, env_name: str) -> bool:
    """Whether a Chrome feature (Translate / extensions) is enabled: a runtime
    override wins, else the env var, else disabled (clean-automation default)."""
    if override is not None:
        return override
    return os.environ.get(env_name, "").lower() in ("1", "true", "yes")


def _restore_profile_tabs(profile_dir: str | None) -> bool:
    """Restore only when a persistent profile explicitly requests it.

    Read on every launch so changes in chrome://settings/onStartup also apply.
    Ephemeral profiles have no previous session to restore.
    """
    if not profile_dir:
        return False
    try:
        with open(os.path.join(profile_dir, "Default", "Preferences"), encoding="utf-8") as f:
            prefs = json.load(f)
        return prefs.get("session", {}).get("restore_on_startup", 5) == 1
    except FileNotFoundError:
        return False
    except (OSError, ValueError, TypeError, AttributeError):
        logger.warning("Could not read Chrome startup preferences in %s", profile_dir)
        return False


def _write_profile_json(path: str, data: dict) -> None:
    """Replace a settings file atomically, preserving its previous copy on error."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _profile_startup_config(profile_dir: str | None) -> dict | None:
    if not profile_dir:
        return None
    try:
        with open(os.path.join(profile_dir, "nodriver-startup.json"), encoding="utf-8") as f:
            config = json.load(f)
        if not isinstance(config, dict) or config.get("mode") not in ("new_tab", "urls", "restore"):
            raise ValueError("unknown startup mode")
        if config["mode"] == "urls":
            _validate_startup_urls(config.get("urls"))
        return config
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ToolFailure(f"Cannot read profile startup configuration: {e}") from e


def _validate_startup_urls(urls: list[str] | None) -> list[str]:
    from urllib.parse import urlsplit

    if not isinstance(urls, list) or not urls:
        raise ToolFailure("startup_mode='urls' requires at least one startup_urls entry.")
    result = []
    for url in urls:
        if not isinstance(url, str) or any(ord(c) < 32 for c in url):
            raise ToolFailure("Startup URLs must be HTTP(S) URLs without control characters.")
        value = url.strip()
        try:
            parsed = urlsplit(value)
            valid = parsed.scheme in ("http", "https") and parsed.hostname
            parsed.port  # validate a supplied port as well
        except ValueError:
            valid = False
        if not valid:
            raise ToolFailure(f"Invalid startup URL: {value!r}. Use an absolute HTTP(S) URL.")
        if value not in result:
            result.append(value)
    return result


def _apply_profile_startup(profile_dir: str) -> None:
    """Apply saved MCP choices only before Chrome opens Preferences."""
    config = _profile_startup_config(profile_dir)
    if config is None:
        return
    path = os.path.join(profile_dir, "Default", "Preferences")
    try:
        with open(path, encoding="utf-8") as f:
            prefs = json.load(f)
    except FileNotFoundError:
        prefs = {}
    session = prefs.setdefault("session", {})
    # MCP opens its configured URLs itself: Chrome protects startup_urls against
    # external edits, and headless Chrome accepts only one launch URL.
    session["restore_on_startup"] = 1 if config["mode"] == "restore" else 5
    session["startup_urls"] = []
    _write_profile_json(path, prefs)


async def _browser_alive(b: uc.Browser) -> bool:
    """Cheap CDP probe to confirm the browser is still usable.

    Probe the browser connection: a tab session can disappear during navigation
    while Chrome is healthy. Treating that as a browser crash kills the entire
    session and loses tabs and captured traffic.
    """
    try:
        import nodriver.cdp.target as cdp_target
        conn = b if callable(getattr(b, "send", None)) else getattr(b, "connection", None)
        if conn is None:
            return False
        await asyncio.wait_for(conn.send(cdp_target.get_targets()), timeout=5)
        return True
    except Exception as exc:
        logger.warning("Browser liveness probe failed: %s", exc)
        return False


async def _ensure_startup_tab(browser: uc.Browser, timeout: float = 5.0) -> uc.Tab:
    """Chrome can expose CDP before it creates/restores its first page.

    A brand-new profile with --restore-last-session can also have no session to
    restore. Wait for pending targets first, then provide its empty startup tab.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while not browser.tabs:
        await browser.update_targets()
        if browser.tabs:
            break
        if asyncio.get_running_loop().time() >= deadline:
            return await browser.get("about:blank", new_tab=True)
        await asyncio.sleep(0.05)
    return browser.tabs[0]


class _ChromeStartupError(RuntimeError, ToolError):
    """Report an expected Chrome launch or attachment failure to the client."""


class _ChromeStartupTimeout(_ChromeStartupError):
    """The owned process never exposed its debugging endpoint."""


async def _start_owned_browser(config: uc.Config, *, grace_period: float = 15) -> uc.Browser:
    """Keep the original process handle even when nodriver's startup probe expires."""
    from nodriver.core.browser import ContraDict

    browser = uc.Browser(config)
    try:
        try:
            await browser.start()
            return browser
        except Exception as exc:
            if "Failed to connect to browser" not in str(exc) or browser._process is None:
                raise
        proc = browser._process
        logger.info("Waiting for Chrome PID %s to expose its debugging endpoint", proc.pid)
        endpoint_ready = False
        deadline = asyncio.timeout(grace_period)
        try:
            async with deadline:
                while proc.returncode is None:
                    try:
                        info = await browser._http.get("version")
                    except OSError:
                        await asyncio.sleep(.2)
                        continue
                    endpoint_ready = True
                    browser.info = ContraDict(info, silent=True)
                    browser.websocket_url = info["webSocketDebuggerUrl"]
                    await browser.attach()
                    await browser.update_targets()
                    return browser
                raise _ChromeStartupError(f"Chrome PID {proc.pid} exited during startup (code {proc.returncode}).")
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            if endpoint_ready:
                raise _ChromeStartupError(
                    f"Chrome PID {proc.pid} exposed its debugging endpoint, "
                    "but the connection did not finish starting within the deadline."
                ) from exc
            raise _ChromeStartupTimeout(
                f"Chrome PID {proc.pid} did not become ready within the startup deadline."
            ) from exc
    except BaseException as exc:
        await _close_browser_and_profile(browser)
        if isinstance(exc, _ChromeStartupTimeout) and browser._process.returncode is None:
            raise _ChromeStartupError(f"{exc} Could not confirm that Chrome exited.") from exc
        raise


async def _get_browser() -> uc.Browser:
    """Start the browser on first tool call (lazy init, protected by mutex).

    Profile precedence:
      1. a persistent profile selected at runtime via use_profile()
      2. the NODRIVER_USER_DATA_DIR env var (explicit persistent dir)
      3. default: an ephemeral temp profile nodriver creates and deletes itself.
    """
    global _browser
    async with _browser_lock:
        target = _connect_target()
        attached = target is not None
        # nodriver derives .stopped from a process it spawned, so a browser we
        # attached to always reports stopped. Taking that at face value would
        # open a fresh connection on every single tool call, so liveness for an
        # attached browser comes from an actual CDP probe instead.
        have_browser = _browser is not None and (attached or not _browser.stopped)

        # Recover from a browser that was closed or crashed between calls: the
        # .stopped flag can lag, which would otherwise make every tool fail with
        # a "no close frame" websocket error until the server restarts.
        if have_browser and not await _browser_alive(_browser):
            if not attached:
                try:
                    _browser.stop()
                except Exception:
                    pass
            _browser = None
            have_browser = False

        if not have_browser:
            _network_markers.clear()
            _marked_tab_counts.clear()
            if attached:
                host, port = target
                try:
                    _browser = await uc.start(host=host, port=port)
                except Exception as e:
                    raise _ChromeStartupError(
                        f"Could not attach to a browser at {host}:{port} ({e}). "
                        "Start Chrome yourself with "
                        f"--remote-debugging-port={port} and a --user-data-dir, "
                        "then try again. Chrome refuses the debugging port when an "
                        "instance is already running on that profile."
                    ) from e
                logger.info("Attached to the browser already running at %s:%s", host, port)
                await _auto_enable_network_collection(_browser.main_tab)
                return _browser

            headless = os.environ.get("NODRIVER_HEADLESS", "").lower() in ("1", "true", "yes")
            browser_path = os.environ.get("NODRIVER_BROWSER_PATH", None)
            proxy = os.environ.get("NODRIVER_PROXY", None)

            kwargs: dict[str, Any] = {"headless": headless}

            data_dir = _selected_profile_dir or os.environ.get("NODRIVER_USER_DATA_DIR")
            if data_dir:
                os.makedirs(data_dir, exist_ok=True)
                _apply_profile_startup(data_dir)
                kwargs["user_data_dir"] = data_dir
                logger.info("Using persistent profile dir: %s", data_dir)
            else:
                # Omit user_data_dir -> nodriver uses a fresh temp profile it
                # auto-removes on exit. No collisions between concurrent instances.
                logger.info("Using an ephemeral temp profile (auto-cleaned)")

            if browser_path:
                kwargs["browser_executable_path"] = browser_path

            extensions_on = _feature_enabled(_enable_extensions, "NODRIVER_ENABLE_EXTENSIONS")
            # The master switch gates unpacked extensions too: manage_extensions
            # ("off") has to turn everything off, not just what the profile
            # installed. The paths stay registered so "on" brings them back.
            unpacked = (
                [p for p in _loaded_extensions if os.path.isdir(p)] if extensions_on else []
            )

            # Chrome keeps only the LAST --disable-features on the command line,
            # and nodriver always passes one of its own. Build a single merged
            # switch (ours lands last and wins) so neither side silently drops
            # the other's entries.
            #
            # Clean-automation defaults, each re-enable-able via an env var:
            #   - suppress the Google Translate popup  (NODRIVER_ENABLE_TRANSLATE=true)
            #   - block externally-installed extensions + their "action required"
            #     prompts                              (NODRIVER_ENABLE_EXTENSIONS=true)
            disabled_features = ["IsolateOrigins", "site-per-process"]
            if not _feature_enabled(_enable_translate, "NODRIVER_ENABLE_TRANSLATE"):
                disabled_features.append("Translate")
            if unpacked:
                # Chrome 137+ ignores --load-extension unless this kill switch
                # is itself switched off.
                disabled_features.append("DisableLoadExtensionCommandLineSwitch")

            browser_args: list[str] = [f"--disable-features={','.join(disabled_features)}"]
            if not extensions_on:
                browser_args.append("--disable-extensions")
            # Chrome treats a window another window covers as hidden: timers drop
            # to ~1/s, rAF stops, and input delivery to the renderer becomes
            # unreliable — while every tool still reports success. That is
            # guaranteed the moment two agents each own a browser, and it is why
            # Puppeteer and Playwright both pass these three by default.
            # --window-size also fixes outerWidth/outerHeight reading 0, which is
            # itself a fingerprint signal on a server whose point is not standing out.
            browser_args += [
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-background-timer-throttling",
                "--window-size=1280,900",
            ]
            browser_args.extend(_extra_browser_args)
            # set_proxy wins over the environment: it is the explicit, current
            # instruction, and the env var is a deployment default.
            proxy = _proxy_config.get("server") or proxy
            if proxy:
                browser_args.append(f"--proxy-server={proxy}")
                bypass = _proxy_config.get("bypass")
                if bypass:
                    browser_args.append(f"--proxy-bypass-list={bypass}")
                logger.info("Proxy configured: %s", proxy)
            # An explicit startup URL overrides Chrome's previous session (and
            # adds an unwanted blank tab). Honor the profile's startup choice.
            # The switch also restores after a client/process crash without a
            # recovery-bubble click. A temp profile still starts on a blank tab.
            startup_config = _profile_startup_config(data_dir)
            if startup_config and startup_config["mode"] != "restore":
                browser_args = [arg for arg in browser_args if arg != "--restore-last-session"]
            if startup_config and startup_config["mode"] == "urls":
                # Chrome can reset externally changed startup_urls as a
                # protected preference. Explicit validated URLs are reliable.
                browser_args.append(startup_config["urls"][0])
            elif _restore_profile_tabs(data_dir) or "--restore-last-session" in browser_args:
                if "--restore-last-session" not in browser_args:
                    browser_args.append("--restore-last-session")
            elif not data_dir:
                browser_args.append("about:blank")
            for attempt in range(2):
                # nodriver mutates its config with the selected host, port and
                # extension flags. A retry needs its own config and temp profile.
                config = uc.Config(**kwargs, browser_args=browser_args.copy())
                for path in unpacked:
                    config.add_extension(path)
                try:
                    _browser = await _start_owned_browser(config)
                    break
                except _ChromeStartupTimeout as exc:
                    if data_dir or attempt == 1:
                        raise
                    logger.warning("%s Retrying once with a fresh temporary profile.", exc)

            logger.info(
                "Browser started (headless=%s, profile=%s)",
                headless, _selected_profile_name or "temp",
            )

            # Arm proxy authentication before anything can navigate. Arming it
            # per tab is too late for that tab's first request: the challenge
            # arrives, nothing answers it, and Chrome shows its own "problem with
            # the proxy server" page instead of the site.
            if _proxy_config.get("username"):
                try:
                    await _auto_enable_proxy_auth(_browser.main_tab)
                except Exception as e:  # noqa: BLE001 - a proxy is not worth failing the start
                    logger.warning("could not arm proxy auth at startup: %r", e)

            # Record ownership of a throwaway profile, so that if this process
            # is killed before it can clean up, the next start knows the
            # directory is ours and that nobody is using it any more.
            config = getattr(_browser, "config", None)
            if config is not None and not getattr(config, "uses_custom_data_dir", True):
                _claim_temp_profile(str(config.user_data_dir))

            # Auto-enable network collection on the first tab.
            # Console collection is opt-in because Runtime.enable() can be detected.
            await _auto_enable_network_collection(await _ensure_startup_tab(_browser))
            if startup_config and startup_config["mode"] == "urls":
                for url in startup_config["urls"][1:]:
                    tab = await _browser.get(url, new_tab=True)
                    await _auto_enable_network_collection(tab)
    return _browser


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------
mcp = MCPServer(
    "nodriver-mcp",
    instructions=inspect.cleandoc(
        """
        Give your agent a full Chrome workspace: browser automation via nodriver,
        with navigation, extraction, network capture and passive security checks.
        Reuse logins through persistent profiles and run isolated browsers side by
        side. Direct CDP control requires no ChromeDriver binary.

        A clean fingerprint is only part of what anti-bot systems weigh: IP reputation,
        request history and behaviour count too, so a challenge from Cloudflare, DataDome
        or similar is still possible. When one appears, first wait_for(["text from the
        real page"]) — some clear on their own within seconds. cf_verify attempts
        supported Cloudflare checkboxes and needs the optional `nodriver-mcp[cf]` extra.

        Reading a page
          * For a known control, use find_elements with its accessible name and role,
            then use the returned uid with click or fill. Check the context of duplicate
            matches. For an unfamiliar page, take_snapshot shows the accessibility tree.
          * Use take_screenshot ONLY when you need pixels (layout checks, visual
            regression). It cannot be searched and costs far more than a snapshot.
          * For bulk text or scraping, get_page_content (innerText/HTML) and
            query_selector (CSS) are cheaper than a snapshot and need no uids.

        The uid lifecycle
          A uid belongs to the tab and element that produced it. After an "unknown uid"
          error, find the element again or take a fresh snapshot.

        Typical flow
          new_page(url) -> find_elements(role="button", name="More results") ->
          click(uid) -> wait_for(["Results loaded"], include_snapshot=False)

        Observing network traffic
          Call mark_network before the action, then list_network_requests(since=marker)
          in the same tab. Pass a relevant request ID to get_network_request for details.
          The marker shows when a request started; background requests can also appear.

        Staying logged in
          The browser starts on a throwaway profile that is deleted on exit. To keep a
          login, create_profile(name) + use_profile(name), or save_session/load_session.
          For persistent profiles, set_browser_flags(startup_mode="restore") resumes
          previous tabs; "urls" opens startup_urls and "new_tab" is the default.
          Use restart=False to save the choice without closing current tabs. After an
          MCP restart, select the same profile again with use_profile(name).

        Note: Chrome is launched lazily on the very first tool call, so that one call can
        take a few seconds longer than the rest. That is expected.
        """
    ),
)


class ToolFailure(ToolError):
    """A tool tried to do its job and could not.

    Raised rather than returned, because MCP's `isError` is what tells a client
    that a call failed — and returning the failure as an ordinary result made it
    indistinguishable from page data. The message still reaches the model in
    full; the flag is what was missing.

    It is not for a bad argument, which never reaches the tool: the router
    rejects those. It is for the honest "I could not": an element that is
    covered, a selector that matches nothing, a proxy that refuses.
    """


def tool(
    *,
    title: str,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
    open_world: bool = False,
):
    """Register an MCP tool, with the metadata clients actually consume.

    Two things a bare ``@mcp.tool()`` leaves on the table:

    * the docstring ships verbatim, so every description carries this file's
      indentation into every request. ``inspect.cleandoc`` strips it.
    * no behaviour hints. Clients use them to group permissions and to
      auto-approve read-only tools instead of prompting for each snapshot.

    ``title`` is set both on the tool and in its annotations, since clients are
    split on which one they read.
    """

    def decorator(fn):
        return mcp.tool(
            title=title,
            description=inspect.cleandoc(fn.__doc__ or ""),
            annotations=ToolAnnotations(
                title=title,
                read_only_hint=read_only,
                destructive_hint=destructive,
                idempotent_hint=idempotent,
                open_world_hint=open_world,
            ),
        )(fn)

    return decorator


# ---------------------------------------------------------------------------
# Reusable parameter types
# ---------------------------------------------------------------------------
# Declared once so a concept reads identically on every tool that takes it. In
# particular the uid contract (snapshot -> uid -> act, stale uids need a new
# snapshot) is restated on every tool that consumes one, because that is the
# single thing models most often get wrong.

Uid = Annotated[
    str,
    Field(description=(
        'Element uid from find_elements or take_snapshot, e.g. "4_12". '
        'If it becomes stale, look up the element again in the same tab.'
    )),
]

IncludeSnapshot = Annotated[
    bool,
    Field(description=(
        "Append a fresh page snapshot to the response. Worth it when this action "
        "changes the page and take_snapshot would be your next call anyway — it "
        "saves a round trip, at the cost of a much larger response."
    )),
]

DevicePreset = Annotated[
    str,
    Field(description=(
        "Device to emulate — sets user agent, UA client hints, viewport, device "
        'pixel ratio and touch together. Presets: "pixel_7" (aliases: pixel7, '
        'android, android_phone), "pixel_7_landscape" (pixel7_landscape, '
        'android_landscape), "ipad_air" (ipadair, ipad, tablet). Case, spaces and '
        "-/_ are normalised. Empty string leaves emulation unchanged."
    )),
]

ColorScheme = Annotated[
    Literal["", "dark", "light", "auto"],
    Field(description=(
        'Emulate the prefers-color-scheme media feature. "auto" clears a previous '
        "override; empty string leaves it unchanged."
    )),
]

NetworkConditions = Annotated[
    Literal["", "Offline", "Slow 3G", "Fast 3G", "Slow 4G", "Fast 4G"],
    Field(description=(
        'Throttle the network to a preset profile. "Offline" cuts the connection '
        "entirely. Empty string leaves throttling unchanged."
    )),
]

CpuThrottlingRate = Annotated[
    float,
    Field(ge=0, description=(
        "Slow the CPU by this factor to emulate a low-end device (4 = 4x slower; "
        "1-20 is the useful range). 0 or 1 means no throttling."
    )),
]

Geolocation = Annotated[
    str | None,
    Field(description=(
        'Override geolocation, as "latitude,longitude" (e.g. "37.7749,-122.4194"). '
        "Omit to leave unchanged; pass an empty string to clear a previous override."
    )),
]

TimeoutMs = Annotated[
    int,
    Field(ge=0, description="Maximum wait in milliseconds. 0 uses the built-in default."),
]

ResourceTypeName = Literal[
    "Document", "Stylesheet", "Image", "Media", "Font", "Script",
    "TextTrack", "XHR", "Fetch", "Prefetch", "EventSource", "WebSocket",
    "Manifest", "SignedExchange", "Ping", "CSPViolationReport",
    "Preflight", "FedCM", "Other",
]


async def _active_tab() -> uc.Tab:
    """Return the tab selected via select_page(), else the last-opened tab."""
    browser = await _get_browser()
    if _selected_target_id is not None:
        for t in browser.tabs:
            if t.target and str(t.target.target_id) == _selected_target_id:
                return t
        # Selected tab is gone (closed/crashed); fall through to the default.
    if browser.tabs:
        return browser.tabs[-1]
    return browser.main_tab


# ---------------------------------------------------------------------------
# Shared state for console / network collection
# ---------------------------------------------------------------------------
_console_messages: list[dict] = []
_network_requests: list[dict] = []
_preserved_console_messages: list[list[dict]] = []  # last 3 navigations
_preserved_network_requests: list[list[dict]] = []  # last 3 navigations
_tracing_active = False
_network_collection_enabled_tabs: set[tuple] = set()  # (target_id, session_id) with Network enabled
_network_handler_targets: set[int] = set()  # id(tab) of tabs whose request handler is installed
_frame_worlds: dict[tuple, Any] = {}  # (target_id, frame_id) -> isolated-world execution context
_dialog_tracked_sessions: set[tuple] = set()  # (target_id, session_id) with Page enabled
_dialog_handler_tabs: set[int] = set()  # id(tab) of tabs whose dialog handlers are installed
_open_dialogs: dict[Any, dict] = {}  # target key -> the dialog currently blocking it
_pointer_positions: dict[Any, tuple[float, float]] = {}  # target key -> last pointer position
_proxy_config: dict[str, str] = {}  # server/username/password/bypass, set by set_proxy
_proxy_auth_sessions: set[tuple] = set()  # (target_id, session_id) with Fetch auth handling
_proxy_auth_tabs: set[int] = set()  # id(tab) of tabs whose Fetch handlers are installed
# cf_verify has to change the process working directory; serialise it so two
# calls cannot swap it under each other.
_CF_LOCK = asyncio.Lock()
_console_collection_enabled_tabs: set[int] = set()  # track which tabs have console collection enabled
_console_handlers: dict[int, tuple] = {}  # tab id -> the handlers we registered, so we can remove them
_named_browser_contexts: dict[str, Any] = {}  # isolated_context name -> BrowserContextID
_selected_target_id: str | None = None  # target_id chosen via select_page(); honored by _active_tab()
_request_counter: int = 0  # monotonic id assigned to each collected network request
_extra_info_pending: dict[tuple[str, str], dict] = {}  # (target, request id) -> early wire headers
_NETWORK_MARKER_LIMIT = 64
_network_markers: dict[str, tuple[str, int, int]] = {}  # token -> (target, first seq, tab count)
_marked_tab_counts: dict[str, int] = {}  # includes evicted requests; only tabs with active markers
_audit_issues: list[tuple[str, dict]] = []  # (target key, DevTools issue) since that tab's last navigation
_console_counter: int = 0  # monotonic id assigned to each collected console message

_DEVICE_PRESETS: dict[str, dict[str, Any]] = {
    "pixel_7": {
        "aliases": ["pixel7", "android", "android_phone"],
        "viewport": "412x915x2.625,mobile,touch",
        "user_agent": (
            "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/150.0.0.0 Mobile Safari/537.36"
        ),
        "platform": "Android",
        "accept_language": "en-US,en",
        "metadata": {
            "platform": "Android",
            "platform_version": "14",
            "architecture": "arm",
            "model": "Pixel 7",
            "mobile": True,
            "form_factors": ["Mobile"],
        },
    },
    "pixel_7_landscape": {
        "aliases": ["pixel7_landscape", "android_landscape"],
        "viewport": "915x412x2.625,mobile,touch,landscape",
        "user_agent": (
            "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/150.0.0.0 Mobile Safari/537.36"
        ),
        "platform": "Android",
        "accept_language": "en-US,en",
        "metadata": {
            "platform": "Android",
            "platform_version": "14",
            "architecture": "arm",
            "model": "Pixel 7",
            "mobile": True,
            "form_factors": ["Mobile"],
        },
    },
    "ipad_air": {
        "aliases": ["ipadair", "tablet", "ipad"],
        # iPad reports as desktop-class Safari with touch (not a 'mobile' UA-CH).
        "viewport": "820x1180x2,touch",
        "user_agent": (
            "Mozilla/5.0 (iPad; CPU OS 17_6 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1"
        ),
        "platform": "iOS",
        "accept_language": "en-US,en",
        # Safari does not send Sec-CH-UA client hints; omit UA-CH metadata.
        "metadata": None,
    },
}

class _ElementRef(NamedTuple):
    target: str
    loader: str
    backend: int


# Stable uids shared by find_elements and take_snapshot.
_snapshot_id: int = 0
_unique_id_to_mcp_id: dict[str, str] = {}  # target, frame, loader and backend node -> stable uid
_uid_to_element: dict[str, _ElementRef] = {}  # only controls actually returned to the caller

# Boolean property mapping (same as chrome-devtools-mcp SnapshotFormatter)
_BOOL_PROPERTY_MAP: dict[str, str] = {
    "disabled": "disableable",
    "expanded": "expandable",
    "focused": "focusable",
    "selected": "selectable",
}

# Properties already rendered in the main line or internal-only
_EXCLUDED_PROPERTIES: set[str] = {"role", "name", "children", "elementHandle"}

# Properties Puppeteer doesn't expose — suppress to match chrome-devtools-mcp output
_SUPPRESS_PROPERTIES: set[str] = {
    "focusable", "editable", "settable", "busy", "live", "relevant", "atomic",
    "hidden", "controls", "describedby", "details", "errormessage", "flowto",
    "labelledby", "owns", "activedescendant",
}

# Roles to skip entirely (node AND all descendants) — Chrome internals
_SKIP_ROLES: set[str] = {"InlineTextBox", "ListMarker"}

# Roles to collapse (skip node, promote children) — container noise.
# The Layout* and table roles are pure scaffolding on sites that lay out with
# tables: they carry no name and cost a line each, which on a link-dense page is
# a sizeable share of the snapshot.
_COLLAPSE_ROLES: set[str] = {
    "generic", "list", "listitem", "paragraph", "strong", "emphasis", "code",
    "group", "Section", "blockquote", "figure", "mark", "subscript",
    "superscript", "insertion", "deletion", "DescriptionList",
    "DescriptionListTerm", "DescriptionListDetail", "time", "Abbr", "Ruby",
    "RubyAnnotation", "term", "definition", "feed", "log", "marquee",
    "timer", "directory", "tooltip",
    "LayoutTable", "LayoutTableRow", "LayoutTableCell", "LineBreak",
}
# Deliberately NOT collapsed: row, cell, columnheader, rowheader. Chrome already
# distinguishes presentational tables (the Layout* roles above) from data ones,
# and flattening a real table would leave values with no row to belong to.

# Modifier keys for press_key combo support
_MODIFIER_KEYS = {"Control", "Shift", "Alt", "Meta"}


def _preserve_on_navigation() -> None:
    """Rotate current console/network messages into preserved history (last 3 navigations)."""
    if _console_messages:
        _preserved_console_messages.append(list(_console_messages))
        if len(_preserved_console_messages) > 3:
            _preserved_console_messages.pop(0)
        _console_messages.clear()
    if _network_requests:
        _preserved_network_requests.append(list(_network_requests))
        if len(_preserved_network_requests) > 3:
            _preserved_network_requests.pop(0)
        _network_requests.clear()


# ---------------------------------------------------------------------------
# Auto-collection for network (console collection is explicit)
# ---------------------------------------------------------------------------
def _append_network_request(target: str, record: dict) -> None:
    global _request_counter
    record["target"] = target
    record["seq"] = _request_counter
    _request_counter += 1
    if target in _marked_tab_counts:
        _marked_tab_counts[target] += 1
    _network_requests.append(record)
    if len(_network_requests) > 1000:
        _network_requests.pop(0)


async def _auto_enable_network_collection(tab: uc.Tab) -> None:
    """Enable network collection on this tab's current CDP session.

    Keyed by (target, session) rather than by the Tab object. Network.enable is a
    per-session command, and id(tab) does not change when the session under it
    does — so the guard used to skip the one call that mattered, leaving the
    domain enabled only on a session nobody was talking to any more. Measured
    symptom: get_network_request could not retrieve a single response body, and
    block_resources reported success while every image still loaded.
    """
    import nodriver.cdp.network as cdp_net

    session_id = getattr(tab, "session_id", None)
    if not session_id:
        # No session yet: tab.send would go to the browser-level connection and
        # enable Network there instead. That scope stays enabled, so once the page
        # session is enabled too, Chrome reports every request twice and
        # nodriver's dispatcher — which ignores sessionId — delivers both. Skip;
        # the next call, after the attach, does it on the right session.
        return
    session_key = (getattr(tab, "target_id", None), session_id)
    if session_key in _network_collection_enabled_tabs:
        return
    _network_collection_enabled_tabs.add(session_key)
    # The handler belongs to the Tab object, not the session: adding it again
    # after a session change records every later request twice. id(tab) is the
    # right key here for the same reason it was the wrong one for the enable —
    # it tracks the object the handler is attached to, not the session state.
    needs_handler = id(tab) not in _network_handler_targets

    async def _on_request(event: cdp_net.RequestWillBeSent):
        try:
            # ResourceType is an enum whose str() is "ResourceType.XHR", not
            # "XHR" — storing that made the resource_types filter in
            # list_network_requests unmatchable. Unwrap to the CDP value.
            resource_type = getattr(event.type_, "value", event.type_) or "unknown"
            target = _target_key(tab)
            if resource_type == "Document" and str(getattr(event, "frame_id", "")) == target:
                # The main frame is loading a new document (its frame id is the
                # target id): the previous page's issues no longer apply.
                _audit_issues[:] = [i for i in _audit_issues if i[0] != target]
            post_data = getattr(event.request, "post_data", None)
            record = {
                "id": str(event.request_id),
                "url": event.request.url,
                "method": event.request.method,
                "timestamp": str(event.timestamp),
                "type": str(resource_type),
                # For export_har: what was sent, and when on the wall clock (the
                # timestamp above is monotonic and means nothing outside Chrome).
                "wall_time": float(getattr(event, "wall_time", 0) or 0),
                "request_headers": {
                    str(k): str(v) for k, v in dict(getattr(event.request, "headers", None) or {}).items()
                },
                "post_data": post_data[:100_000] if post_data else None,
                "post_data_truncated": bool(post_data and len(post_data) > 100_000),
                "initiator": _compact_initiator(getattr(event, "initiator", None)),
                # Filled in by the response-side handlers below. Until then the
                # request is genuinely still in flight, and saying so is the point:
                # a pending request and a completed 200 used to look identical.
                "status": None,
                "status_text": "",
                "mime_type": "",
                "response_headers": {},
                "from_cache": False,
                "size": None,
                "duration_ms": None,
                "failed": None,
                "redirect_to": None,
            }
            # A redirect arrives as another requestWillBeSent for the SAME request
            # id, carrying the response that caused it. Record where it went, so a
            # 301 chain is visible instead of looking like repeated requests.
            redirect = getattr(event, "redirect_response", None)
            if redirect is not None:
                rec = _latest(event.request_id)
                if rec is not None:
                    rec["status"] = getattr(redirect, "status", None)
                    rec["status_text"] = getattr(redirect, "status_text", "") or ""
                    rec["redirect_to"] = event.request.url
                    rec["response_headers"] = {
                        str(k): str(v) for k, v in dict(getattr(redirect, "headers", None) or {}).items()
                    }
            early = _extra_info_pending.pop((target, str(event.request_id)), None)
            if early:
                record.update(early)
            _append_network_request(target, record)
        except Exception:
            pass

    def _latest(request_id: Any) -> dict | None:
        """The most recent record for this request id that is still open."""
        wanted = str(request_id)
        target = _target_key(tab)
        # A navigation in another tab can rotate the record before the response.
        for batch in (_network_requests, *reversed(_preserved_network_requests)):
            for rec in reversed(batch):
                if rec["id"] == wanted and rec["target"] == target and rec.get("redirect_to") is None:
                    return rec
        return None

    # The headers above are the ones the renderer built. Cookie and Set-Cookie,
    # and everything else the network stack adds, only appear in the ExtraInfo
    # events — which can arrive before the event they belong to, so an early
    # one waits in _extra_info_pending until its record exists.
    def _attach_extra(request_id: Any, key: str, headers: Any) -> None:
        values = {str(k): str(v) for k, v in dict(headers or {}).items()}
        rec = _latest(request_id)
        if rec is not None and key not in rec:
            rec[key] = values
            return
        _extra_info_pending.setdefault((_target_key(tab), str(request_id)), {})[key] = values
        while len(_extra_info_pending) > 500:
            _extra_info_pending.pop(next(iter(_extra_info_pending)))

    async def _on_request_extra(event: cdp_net.RequestWillBeSentExtraInfo):
        try:
            _attach_extra(event.request_id, "request_headers_raw", event.headers)
        except Exception:
            pass

    async def _on_response_extra(event: cdp_net.ResponseReceivedExtraInfo):
        try:
            _attach_extra(event.request_id, "response_headers_raw", event.headers)
        except Exception:
            pass

    # What DevTools shows in its Issues panel: CSP violations, mixed content,
    # rejected cookies, CORS errors. It has to be collected live — Audits.enable
    # replays the renderer's issues, but not the cookie issues the browser
    # raises during a navigation (measured: a SameSite=None cookie without
    # Secure was reported live and never again). The domain has no effect on
    # the page; it only reports.
    async def _on_issue(event: _RawIssueAdded):
        try:
            _audit_issues.append((_target_key(tab), event.issue))
            if len(_audit_issues) > 1000:
                _audit_issues.pop(0)
        except Exception:
            pass

    async def _on_response(event: cdp_net.ResponseReceived):
        try:
            rec = _latest(event.request_id)
            if rec is None:
                return
            r = event.response
            rec["status"] = getattr(r, "status", None)
            rec["status_text"] = getattr(r, "status_text", "") or ""
            rec["mime_type"] = getattr(r, "mime_type", "") or ""
            rec["from_cache"] = bool(getattr(r, "from_disk_cache", False))
            headers = getattr(r, "headers", None)
            if headers:
                # CDP Headers is a dict subclass; copy so later mutation cannot
                # reach into the event object.
                rec["response_headers"] = {str(k): str(v) for k, v in dict(headers).items()}
            timing = getattr(r, "timing", None)
            if timing is not None:
                rec["_request_time"] = getattr(timing, "request_time", None)
                # Milliseconds relative to request_time, -1 where a phase did
                # not happen (a reused connection has no DNS or connect).
                rec["timing"] = {
                    name: float(getattr(timing, name, -1) if getattr(timing, name, None) is not None else -1)
                    for name in _TIMING_FIELDS
                }
            rec["protocol"] = getattr(r, "protocol", "") or ""
            rec["remote_ip"] = getattr(r, "remote_ip_address", "") or ""
            rec["security"] = _compact_security_details(getattr(r, "security_details", None))
        except Exception:
            pass

    async def _on_finished(event: cdp_net.LoadingFinished):
        try:
            rec = _latest(event.request_id)
            if rec is None:
                return
            rec["size"] = int(getattr(event, "encoded_data_length", 0) or 0)
            rec["failed"] = False
            start = rec.get("_request_time")
            if start:
                rec["duration_ms"] = round((float(event.timestamp) - float(start)) * 1000, 1)
        except Exception:
            pass

    def _socket(request_id: Any) -> dict | None:
        rec = _latest(request_id)
        return rec if rec is not None and rec["type"] == "WebSocket" else None

    def _add_frame(request_id: Any, direction: str, event: Any) -> None:
        rec = _socket(request_id)
        if rec is None:
            return
        frame = getattr(event, "response", None)
        opcode = getattr(frame, "opcode", None)
        payload = getattr(frame, "payload_data", "") or ""
        rec["frames"].append({
            "dir": direction,
            # opcode 1 is text; anything else is base64 binary, and saying which
            # matters because the payload is unreadable otherwise.
            "kind": "text" if opcode == 1 else f"opcode {opcode:g}" if opcode else "?",
            "data": payload[:_WS_PAYLOAD_CHARS],
            "truncated": len(payload) > _WS_PAYLOAD_CHARS,
        })
        rec["frames_sent" if direction == "sent" else "frames_received"] += 1
        if len(rec["frames"]) > _WS_FRAME_CAP:
            rec["frames"].pop(0)
            rec["frames_dropped"] += 1

    async def _on_ws_created(event: cdp_net.WebSocketCreated):
        try:
            _append_network_request(_target_key(tab), {
                "id": str(event.request_id),
                "url": event.url,
                "method": "GET",
                "timestamp": "",
                "type": "WebSocket",
                "status": None, "status_text": "", "mime_type": "",
                "response_headers": {}, "from_cache": False, "size": None,
                "duration_ms": None, "failed": None, "redirect_to": None,
                "frames": [], "frames_sent": 0, "frames_received": 0,
                "frames_dropped": 0, "closed": False,
            })
        except Exception:
            pass

    async def _on_ws_handshake(event: cdp_net.WebSocketHandshakeResponseReceived):
        try:
            rec = _socket(event.request_id)
            if rec is None:
                return
            r = event.response
            rec["status"] = getattr(r, "status", None)
            rec["status_text"] = getattr(r, "status_text", "") or ""
            headers = getattr(r, "headers", None)
            if headers:
                rec["response_headers"] = {str(k): str(v) for k, v in dict(headers).items()}
        except Exception:
            pass

    async def _on_ws_sent(event: cdp_net.WebSocketFrameSent):
        try:
            _add_frame(event.request_id, "sent", event)
        except Exception:
            pass

    async def _on_ws_received(event: cdp_net.WebSocketFrameReceived):
        try:
            _add_frame(event.request_id, "recv", event)
        except Exception:
            pass

    async def _on_es_message(event: cdp_net.EventSourceMessageReceived):
        # Server-sent events, one entry per message, the way a socket's frames
        # are kept — so a push stream is readable without capture_bodies.
        try:
            rec = _latest(event.request_id)
            if rec is None:
                return
            data = getattr(event, "data", "") or ""
            messages = rec.setdefault("messages", [])
            messages.append({
                "event": getattr(event, "event_name", "") or "message",
                "id": getattr(event, "event_id", "") or "",
                "data": data[:_WS_PAYLOAD_CHARS],
                "truncated": len(data) > _WS_PAYLOAD_CHARS,
            })
            rec["messages_total"] = rec.get("messages_total", 0) + 1
            if len(messages) > _WS_FRAME_CAP:
                messages.pop(0)
        except Exception:
            pass

    async def _on_ws_closed(event: cdp_net.WebSocketClosed):
        try:
            rec = _socket(event.request_id)
            if rec is not None:
                rec["closed"] = True
        except Exception:
            pass

    async def _on_ws_error(event: cdp_net.WebSocketFrameError):
        try:
            rec = _socket(event.request_id)
            if rec is not None:
                rec["failed"] = True
                rec["status_text"] = getattr(event, "error_message", "") or "frame error"
        except Exception:
            pass

    async def _on_failed(event: cdp_net.LoadingFailed):
        try:
            rec = _latest(event.request_id)
            if rec is None:
                return
            rec["failed"] = True
            rec["status_text"] = (
                getattr(event, "error_text", "") or "" ) or rec.get("status_text", "")
            if getattr(event, "canceled", False):
                rec["status_text"] = (rec["status_text"] + " (canceled)").strip()
        except Exception:
            pass

    try:
        # The buffer sizes are the whole reason get_network_request could not
        # return a response body: with them omitted Chrome keeps no resource
        # bodies, so Network.getResponseBody answered "No resource with given
        # identifier found" for every request, including one issued a second
        # earlier. DevTools itself passes these. Measured: without them 0 of 3
        # bodies were retrievable, with them the same JSON came back in full.
        await tab.send(
            cdp_net.enable(
                max_total_buffer_size=50_000_000,
                max_resource_buffer_size=10_000_000,
            )
        )
        if needs_handler:
            tab.add_handler(cdp_net.RequestWillBeSent, _on_request)
            tab.add_handler(cdp_net.ResponseReceived, _on_response)
            tab.add_handler(cdp_net.LoadingFinished, _on_finished)
            tab.add_handler(cdp_net.LoadingFailed, _on_failed)
            tab.add_handler(cdp_net.WebSocketCreated, _on_ws_created)
            tab.add_handler(cdp_net.WebSocketHandshakeResponseReceived, _on_ws_handshake)
            tab.add_handler(cdp_net.WebSocketFrameSent, _on_ws_sent)
            tab.add_handler(cdp_net.WebSocketFrameReceived, _on_ws_received)
            tab.add_handler(cdp_net.WebSocketClosed, _on_ws_closed)
            tab.add_handler(cdp_net.WebSocketFrameError, _on_ws_error)
            tab.add_handler(cdp_net.RequestWillBeSentExtraInfo, _on_request_extra)
            tab.add_handler(cdp_net.ResponseReceivedExtraInfo, _on_response_extra)
            tab.add_handler(_RawIssueAdded, _on_issue)
            tab.add_handler(cdp_net.EventSourceMessageReceived, _on_es_message)
            _network_handler_targets.add(id(tab))
    except Exception:
        _network_collection_enabled_tabs.discard(session_key)
        return
    try:
        await tab.send(_cdp("Audits.enable"))
    except Exception:
        pass  # the network log does not depend on it


class _RawIssueAdded:
    """Audits.issueAdded, left as the dict Chrome sent.

    nodriver parses every event before it looks for a handler, and its typed
    parser raises on any issue code newer than its bindings — measured on
    github.com, where "LazyLoadImageIssue" filled the log with tracebacks and the
    issue itself was lost. Registered in place of nodriver's parser below.
    """

    def __init__(self, issue: dict) -> None:
        self.issue = issue

    @classmethod
    def from_json(cls, json: dict) -> "_RawIssueAdded":
        return cls(json.get("issue") or {})


def _install_raw_issue_parser() -> None:
    import nodriver.cdp.util as cdp_util

    cdp_util._event_parsers["Audits.issueAdded"] = _RawIssueAdded


_install_raw_issue_parser()


_TIMING_FIELDS = (
    "proxy_start", "proxy_end", "dns_start", "dns_end", "connect_start", "connect_end",
    "ssl_start", "ssl_end", "worker_start", "worker_ready", "send_start", "send_end",
    "receive_headers_end",
)


def _timing_phases(req: dict) -> dict[str, float] | None:
    """Where a request's time went, in ms: the phases DevTools' Timing tab shows.

    A phase that did not happen is left out rather than reported as 0 — a
    reused connection has no DNS lookup, and saying "dns 0ms" would claim one.
    """
    t = req.get("timing")
    if not t:
        return None

    def span(start: str, end: str) -> float | None:
        a, b = t.get(start, -1), t.get(end, -1)
        return b - a if a >= 0 and b >= 0 else None

    phases: dict[str, float] = {}
    firsts = [t[k] for k in ("proxy_start", "dns_start", "connect_start", "send_start") if t.get(k, -1) >= 0]
    if firsts:
        phases["queued"] = min(firsts)
    for name, (start, end) in {
        "proxy": ("proxy_start", "proxy_end"), "dns": ("dns_start", "dns_end"),
        "connect": ("connect_start", "connect_end"), "tls": ("ssl_start", "ssl_end"),
        "service worker": ("worker_start", "worker_ready"), "send": ("send_start", "send_end"),
        "wait": ("send_end", "receive_headers_end"),
    }.items():
        value = span(start, end)
        if value is not None:
            phases[name] = value
    duration = req.get("duration_ms")
    if duration is not None and t.get("receive_headers_end", -1) >= 0:
        phases["download"] = max(float(duration) - t["receive_headers_end"], 0.0)
    return phases


def _format_timing(req: dict) -> str:
    phases = _timing_phases(req)
    if not phases:
        return ""
    parts = []
    for name, ms in phases.items():
        label = "wait (TTFB)" if name == "wait" else name
        parts.append(f"{label} {ms:.1f}ms")
    if "dns" not in phases and "connect" not in phases and "service worker" not in phases:
        parts.append("connection reused")
    return ", ".join(parts)


def _compact_initiator(initiator: Any) -> dict | None:
    """What caused a request: the parser, a script (which frame), a preload…"""
    if initiator is None:
        return None
    kind = getattr(initiator, "type_", "") or ""
    out: dict[str, Any] = {"type": str(getattr(kind, "value", kind))}
    if getattr(initiator, "url", None):
        out["url"] = initiator.url
        line = getattr(initiator, "line_number", None)
        if line is not None:
            out["line"] = int(line) + 1  # CDP counts from 0; editors from 1
    stack = getattr(initiator, "stack", None)
    while stack is not None:
        # The innermost frame with a URL is the code that made the call; an
        # async boundary (fetch in a .then) moves it into a parent stack.
        for frame in getattr(stack, "call_frames", None) or []:
            if getattr(frame, "url", ""):
                out["frame"] = {
                    "url": frame.url,
                    "function": getattr(frame, "function_name", "") or "(anonymous)",
                    "line": int(getattr(frame, "line_number", 0)) + 1,
                    "column": int(getattr(frame, "column_number", 0)) + 1,
                }
                return out
        stack = getattr(stack, "parent", None)
    return out


def _format_initiator(req: dict) -> str:
    init = req.get("initiator")
    if not init:
        return ""
    frame = init.get("frame")
    if frame:
        return f"{init['type']} — {frame['function']}() at {frame['url']}:{frame['line']}:{frame['column']}"
    if init.get("url"):
        return f"{init['type']} — {init['url']}" + (f":{init['line']}" if init.get("line") else "")
    return init["type"]


def _compact_security_details(details: Any) -> dict | None:
    """The TLS facts audit_security reports, from a response's securityDetails."""
    if details is None:
        return None
    compliance = getattr(details, "certificate_transparency_compliance", None)
    return {
        "protocol": getattr(details, "protocol", "") or "",
        "cipher": getattr(details, "cipher", "") or "",
        "key_exchange": getattr(details, "key_exchange_group", None) or getattr(details, "key_exchange", "") or "",
        "subject": getattr(details, "subject_name", "") or "",
        "issuer": getattr(details, "issuer", "") or "",
        "valid_from": float(getattr(details, "valid_from", 0) or 0),
        "valid_to": float(getattr(details, "valid_to", 0) or 0),
        "san": list(getattr(details, "san_list", None) or [])[:20],
        "ct": str(getattr(compliance, "value", compliance) or ""),
    }


def _request_outcome(req: dict) -> str:
    """A short verdict for one request, so failures are visible at a glance.

    A 500, a 404, a redirect, a DNS failure and a request still in flight used to
    render as identical lines, which made the network log useless for the one job
    it has: telling you which request went wrong.
    """
    status = req.get("status")
    # A response that arrived outranks a later transport error. An unconsumed
    # fetch body is aborted by Chrome as a matter of course, and reporting that
    # as FAILED hid the 500 the caller was actually looking for.
    if status is None:
        if req.get("failed"):
            return f"FAILED({req.get('status_text') or 'error'})"
        return "pending"
    if req.get("redirect_to"):
        # ASCII on purpose: this string can end up on a cp1252 Windows console.
        return f"{status}->"
    if req.get("failed"):
        return f"{status} (body incomplete)"
    return str(status)


# A chatty socket would otherwise grow without bound in a long session.
_WS_FRAME_CAP = 200
_WS_PAYLOAD_CHARS = 2000


def _request_timing(req: dict) -> str:
    if req.get("type") == "WebSocket":
        parts = [f"{req.get('frames_sent', 0)} sent", f"{req.get('frames_received', 0)} recv"]
        if req.get("frames_dropped"):
            parts.append(f"{req['frames_dropped']} dropped")
        if req.get("closed"):
            parts.append("closed")
        return " " + " ".join(parts)
    parts = []
    if req.get("messages_total"):
        parts.append(f"{req['messages_total']} events")
    if req.get("duration_ms") is not None:
        parts.append(f"{req['duration_ms']:g}ms")
    if req.get("size"):
        parts.append(f"{req['size']}B")
    if req.get("from_cache"):
        parts.append("cached")
    if req.get("captured_file"):
        parts.append("saved")
    return " " + " ".join(parts) if parts else ""


async def _auto_enable_proxy_auth(tab: uc.Tab) -> None:
    """Answer the proxy's authentication challenge on this tab.

    Chrome cannot take proxy credentials on the command line — it ignores them in
    a --proxy-server URL — and an authenticating proxy otherwise stops the browser
    at a native dialog no page and no CDP command can dismiss. The page simply
    never loads, and nothing says why. Fetch is the only domain that can answer
    it, via authRequired.

    Only enabled when credentials are actually configured: Fetch pauses every
    request, which costs a round trip each, and there is no reason to pay that for
    a proxy that does not ask.
    """
    import nodriver.cdp.fetch as cdp_fetch

    if not (_proxy_config.get("server") and _proxy_config.get("username")):
        return
    target = getattr(tab, "target_id", None)
    if target in _proxy_auth_sessions:
        return
    # Unlike the network collector, this must NOT wait for a session to exist.
    # A freshly started browser's main tab has none until something sends to it,
    # and waiting means the first navigation's proxy challenge arrives before
    # anything can answer it — which is the whole failure being fixed. Sending
    # attaches the tab, so this both arms and establishes the session.

    async def _on_auth(event: cdp_fetch.AuthRequired):
        try:
            await tab.send(cdp_fetch.continue_with_auth(
                request_id=event.request_id,
                auth_challenge_response=cdp_fetch.AuthChallengeResponse(
                    response="ProvideCredentials",
                    username=_proxy_config.get("username", ""),
                    password=_proxy_config.get("password", ""),
                ),
            ))
        except Exception as e:  # noqa: BLE001 - a failed answer must not wedge the tab
            logger.warning("proxy auth failed: %r", e)

    async def _on_paused(event: cdp_fetch.RequestPaused):
        # Enabling Fetch means every request waits for us to let it through.
        try:
            await tab.send(cdp_fetch.continue_request(request_id=event.request_id))
        except Exception:
            pass

    try:
        await tab.send(cdp_fetch.enable(handle_auth_requests=True))
        _proxy_auth_sessions.add(getattr(tab, "target_id", None))
        tab.add_handler(cdp_fetch.AuthRequired, _on_auth)
        tab.add_handler(cdp_fetch.RequestPaused, _on_paused)
    except Exception as e:  # noqa: BLE001
        logger.warning("could not enable proxy auth handling: %r", e)


async def _auto_enable_dialog_tracking(tab: uc.Tab) -> None:
    """Enable the Page domain so JavaScript dialogs can be answered at all.

    A modal alert/confirm/prompt blocks the renderer, so every later call into the
    page hangs until it is dismissed — and handle_dialog was the one call that
    could not dismiss it, because Chrome only reports a dialog to a client that
    enabled Page, and Page.enable was sent only from navigate_page. A tab reached
    through new_page alone therefore answered "No dialog is showing" while being
    wedged by one, with no way out but closing the tab.

    Page.enable is not Runtime.enable: it does not expose the console-attached
    debugger signal this server deliberately keeps off, and navigate_page has
    always sent it anyway.
    """
    import nodriver.cdp.page as cdp_page

    session_id = getattr(tab, "session_id", None)
    if not session_id:
        return
    key = (getattr(tab, "target_id", None), session_id)
    if key in _dialog_tracked_sessions:
        return
    _dialog_tracked_sessions.add(key)

    target = _target_key(tab)

    async def _on_open(event: cdp_page.JavascriptDialogOpening):
        try:
            kind = getattr(event, "type_", None)
            _open_dialogs[target] = {
                "type": str(getattr(kind, "value", kind) or "dialog"),
                "message": getattr(event, "message", "") or "",
            }
        except Exception:
            pass

    async def _on_closed(event: cdp_page.JavascriptDialogClosed):
        _open_dialogs.pop(target, None)

    try:
        await tab.send(cdp_page.enable())
        if id(tab) not in _dialog_handler_tabs:
            tab.add_handler(cdp_page.JavascriptDialogOpening, _on_open)
            tab.add_handler(cdp_page.JavascriptDialogClosed, _on_closed)
            _dialog_handler_tabs.add(id(tab))
    except Exception:
        _dialog_tracked_sessions.discard(key)


async def _enable_console_collection(tab: uc.Tab) -> bool:
    """Enable console event collection on a tab."""
    tab_id = id(tab)
    if tab_id in _console_collection_enabled_tabs:
        return False

    import nodriver.cdp.runtime as cdp_runtime

    async def _on_console(event):
        global _console_counter
        try:
            parts = []
            args = getattr(event, "args", None) or []
            for a in args:
                try:
                    if isinstance(a, str):
                        parts.append(a)
                    else:
                        parts.append(str(getattr(a, "value", None) or getattr(a, "description", None) or a))
                except Exception:
                    parts.append(str(a))
            msg = {
                "seq": _console_counter,
                "type": str(getattr(event, "type_", "log")),
                "text": " ".join(parts),
                "timestamp": str(getattr(event, "timestamp", "")),
            }
            _console_messages.append(msg)
            _console_counter += 1
            if len(_console_messages) > 1000:
                _console_messages.pop(0)
        except Exception:
            pass

    async def _on_exception(event):
        """Capture uncaught errors and unhandled promise rejections.

        Runtime.consoleAPICalled only fires for explicit console.* calls, so
        without this an uncaught TypeError — the thing you actually want when a
        page is broken — was reported as "0 messages".
        """
        global _console_counter
        try:
            det = getattr(event, "exception_details", None)
            exc = getattr(det, "exception", None)
            text = (
                getattr(exc, "description", None)
                or getattr(exc, "value", None)
                or getattr(det, "text", None)
                or "Uncaught exception"
            )
            url = getattr(det, "url", "") or ""
            line = getattr(det, "line_number", None)
            where = f" ({url}:{line})" if url else ""
            _console_messages.append({
                "seq": _console_counter,
                "type": "error",
                "text": f"{text}{where}",
                "timestamp": str(getattr(event, "timestamp", "")),
            })
            _console_counter += 1
            if len(_console_messages) > 1000:
                _console_messages.pop(0)
        except Exception:
            pass

    try:
        await tab.send(cdp_runtime.enable())
        tab.add_handler(cdp_runtime.ConsoleAPICalled, _on_console)
        tab.add_handler(cdp_runtime.ExceptionThrown, _on_exception)
        _console_handlers[tab_id] = (_on_console, _on_exception)
        _console_collection_enabled_tabs.add(tab_id)
        return True
    except Exception:
        return False


async def _disable_console_collection(tab: uc.Tab) -> bool:
    """Disable console event collection on a tab."""
    tab_id = id(tab)
    if tab_id not in _console_collection_enabled_tabs:
        return False

    import nodriver.cdp.runtime as cdp_runtime

    # remove_handler(event_type, callback) — callback is required. Passing only
    # the type raised TypeError into a bare except, so the handler was never
    # removed and every re-enable added another one, duplicating every message.
    handlers = _console_handlers.pop(tab_id, ())
    for event_type, cb in zip(
        (cdp_runtime.ConsoleAPICalled, cdp_runtime.ExceptionThrown), handlers
    ):
        try:
            tab.remove_handler(event_type, cb)
        except Exception:
            pass

    try:
        await tab.send(cdp_runtime.disable())
    except Exception:
        pass

    _console_collection_enabled_tabs.discard(tab_id)
    return True


# ---------------------------------------------------------------------------
# UID resolution: uid -> DOM element operations
# ---------------------------------------------------------------------------
# CDP reports a node that no longer exists as a bare protocol error. Left
# through, an agent sees "No node with given id found [code: -32000]" and reads
# it as "that element is gone from the page" rather than "your uid is stale" —
# so it retries the same uid instead of re-snapshotting. The whole documented
# recovery rule is the phrase "unknown uid", so that is what has to come out.
_STALE_NODE_MARKERS = (
    "no node with given id",
    "does not belong to the document",
    "node with given id does not belong",
    "could not find node with given id",
)


def _stale_node_message(uid: str, err: Exception) -> str:
    """Phrase a CDP node-lookup failure as the documented stale-uid message."""
    text = str(err)
    if any(m in text.lower() for m in _STALE_NODE_MARKERS):
        return (
            f"Unknown uid '{uid}'. Take a new snapshot first. (The element it "
            "pointed at is no longer in the document — the page re-rendered or "
            "navigated since the snapshot.)"
        )
    return f"Could not resolve uid '{uid}': {text}"


# Returned in place of a value that JSON cannot carry, so evaluate_script can
# say what happened instead of handing back a plausible-looking {}.
_UNSERIALISABLE_KEY = "__nodriver_unserialisable__"

_UNSERIALISABLE_CHECK_JS = (
    " if (__v instanceof Node) return {"
    f" {_UNSERIALISABLE_KEY}: 'a DOM node (<' + "
    "(__v.nodeName || '?').toLowerCase() + '>)' };"
    " if (typeof __v === 'function') return {"
    f" {_UNSERIALISABLE_KEY}: 'a function' }};"
    " if (typeof Window !== 'undefined' && __v instanceof Window) return {"
    f" {_UNSERIALISABLE_KEY}: 'the window object' }};"
    " if (Array.isArray(__v) && __v.some(x => x instanceof Node)) return {"
    f" {_UNSERIALISABLE_KEY}: 'an array of DOM nodes' }};"
    " return __v;"
)


def _wrap_unserialisable_check(expression: str) -> str:
    """Wrap an expression so DOM nodes are reported rather than flattened."""
    return f"(async () => {{ const __v = await ({expression});{_UNSERIALISABLE_CHECK_JS} }})()"


def _reject_hostile_url(url: str) -> None:
    """Refuse URL schemes that wedge the tab instead of navigating it.

    A `javascript:` URL is not a navigation: Chrome runs it in the current
    document and reports net::ERR_ABORTED, which reads like nothing happened.
    If the script opens a dialog, the renderer then blocks — and because the
    navigation "failed", nothing in the server knows a dialog is pending. Every
    later call sits in the 300s CDP timeout with no clue what is wrong. There is
    a tool for running script, so this scheme has no legitimate use here.
    """
    scheme = (url or "").strip()[:12].lower()
    if scheme.startswith("javascript:") or scheme.startswith("vbscript:"):
        raise ToolFailure(
            "Refusing to navigate to a javascript: URL — Chrome runs it against "
            "the current document rather than navigating, reports the navigation "
            "as failed, and leaves the tab wedged if the script opens a dialog. "
            "Use evaluate_script to run code on the page instead."
        )


async def _eval_value(tab: uc.Tab, expression: str) -> Any:
    """Evaluate a JS expression for its value, or None if it could not run.

    For the server's own small measurements — scroll offsets, viewport sizes —
    where a failure should degrade the response rather than fail the tool.
    """
    import nodriver.cdp.runtime as cdp_runtime

    try:
        result = await tab.send(
            cdp_runtime.evaluate(expression=expression, return_by_value=True)
        )
    except Exception:
        return None
    remote, exc = result if isinstance(result, tuple) else (result, None)
    if exc is not None or remote is None:
        return None
    return getattr(remote, "value", None)


async def _checked_backend_id(tab: uc.Tab, uid: str) -> int:
    """Prevent a tab or navigation change from retargeting a saved node id."""
    ref = _uid_to_element.get(uid)
    if ref is None or not ref.target or not ref.loader or ref.target != _target_key(tab):
        raise ValueError(f"Unknown uid '{uid}'. Repeat find_elements or take_snapshot in this tab.")
    try:
        frames = await _frame_list(tab)
    except Exception as exc:
        raise ValueError(f"Could not verify the document for uid '{uid}'. Repeat the lookup.") from exc
    if not any(f["loader_id"] == ref.loader for f in frames):
        raise ValueError(f"Unknown uid '{uid}'. The document changed; repeat find_elements or take_snapshot.")
    return ref.backend


async def _resolve_uid(tab: uc.Tab, uid: str) -> Any:
    """Resolve a snapshot uid to a CDP remote object for element manipulation.

    Returns the remote_object_id that can be used with CDP commands.
    """
    import nodriver.cdp.dom as cdp_dom

    backend_node_id = await _checked_backend_id(tab, uid)
    try:
        result = await tab.send(cdp_dom.resolve_node(
            backend_node_id=cdp_dom.BackendNodeId(backend_node_id)
        ))
    except Exception as e:
        raise ValueError(_stale_node_message(uid, e)) from e
    if result is None:
        raise ValueError(f"Could not resolve uid '{uid}' to a DOM node.")
    return result


async def _get_box_model(tab: uc.Tab, uid: str) -> tuple[float, float]:
    """Get the center coordinates of an element by uid."""
    import nodriver.cdp.dom as cdp_dom

    backend_node_id = await _checked_backend_id(tab, uid)
    try:
        model = await tab.send(cdp_dom.get_box_model(
            backend_node_id=cdp_dom.BackendNodeId(backend_node_id)
        ))
    except Exception as e:
        raise ValueError(_stale_node_message(uid, e)) from e
    # content quad: [x1,y1, x2,y2, x3,y3, x4,y4]
    quad = model.content
    cx = (quad[0] + quad[2] + quad[4] + quad[6]) / 4
    cy = (quad[1] + quad[3] + quad[5] + quad[7]) / 4
    return cx, cy


async def _maybe_snapshot(include_snapshot: bool) -> str:
    """Optionally append a snapshot to the response."""
    if include_snapshot:
        snapshot = await take_snapshot()
        return "\n\n" + snapshot
    return ""


def _format_exception_details(exc: Any) -> str:
    """Human-readable message from a CDP Runtime.ExceptionDetails object."""
    try:
        obj = getattr(exc, "exception", None)
        if obj is not None:
            desc = getattr(obj, "description", None) or getattr(obj, "value", None)
            if desc:
                return str(desc)
        text = getattr(exc, "text", None)
        if text:
            return str(text)
    except Exception:
        pass
    return str(exc)


async def _call_function_on(tab: uc.Tab, **kwargs: Any) -> Any:
    """Send Runtime.callFunctionOn and normalise nodriver's return.

    nodriver returns a ``(RemoteObject, ExceptionDetails | None)`` tuple from
    call_function_on. Unpack it, raise on a JS exception, and return the
    RemoteObject so callers can read ``.value`` directly.
    """
    import nodriver.cdp.runtime as cdp_runtime

    result = await tab.send(cdp_runtime.call_function_on(**kwargs))
    remote, exc = result if isinstance(result, tuple) else (result, None)
    if exc is not None:
        raise RuntimeError(_format_exception_details(exc))
    return remote


_SELECT_CONTENTS = (
    "function() {"
    " this.scrollIntoView({block: 'center', inline: 'center'});"
    " this.focus();"
    " if (this.isContentEditable) {"
    "   const r = document.createRange(); r.selectNodeContents(this);"
    "   const s = getSelection(); s.removeAllRanges(); s.addRange(r);"
    " } else if (this.setSelectionRange) {"
    "   try { this.setSelectionRange(0, (this.value || '').length); } catch (e) {}"
    " }"
    " return true; }"
)


_PROBE_FIELD = (
    "function() {"
    " if (!this || !this.tagName) return null;"
    " const tag = this.tagName.toLowerCase();"
    " return {"
    "   tag: this.isContentEditable ? 'contenteditable' : tag,"
    "   type: (this.getAttribute && this.getAttribute('type') || this.type || '').toLowerCase(),"
    "   readOnly: !!this.readOnly, disabled: !!this.disabled,"
    " }; }"
)

# Typing into these is locale-dependent and does not survive a read-back: a date
# input shows "08/08/2026" while its value is "2026-08-08", so the select-and-type
# path reported an error for a fill that had in fact worked. They are set through
# a scripted assignment plus input+change, and the response says so, the same way
# click discloses its synthetic fallback.
_SCRIPTED_VALUE_TYPES = {
    "date", "month", "week", "time", "datetime-local", "color", "range",
}
# Not value-bearing at all — filling them silently did something else entirely.
_NOT_FILLABLE = {
    "checkbox": "set_checked",
    "radio": "set_checked",
    "file": "upload_file",
    "button": None,
    "submit": None,
    "reset": None,
    "image": None,
}


async def _read_field(tab: uc.Tab, remote_obj: Any, field_type: str = "") -> str:
    """Current value of an input, textarea, select or contenteditable.

    Type-aware, because `el.value` is the wrong property for several of them: a
    checkbox's value is its submit value and never changes when it is ticked, so
    comparing it made the check vacuous — fill reported success for a radio that
    was never selected.
    """
    if field_type in ("checkbox", "radio"):
        expr = "function() { return this.checked ? 'true' : 'false'; }"
    else:
        expr = "function() { return this.isContentEditable ? this.innerText : (this.value ?? ''); }"
    obj = await _call_function_on(
        tab, function_declaration=expr, object_id=remote_obj.object_id, return_by_value=True
    )
    if obj is None or obj.value is None:
        return ""
    return str(obj.value)


async def _select_options(tab: uc.Tab, remote_obj: Any) -> list[dict]:
    """Every option of a <select>, so a failure can name the real choices."""
    obj = await _call_function_on(
        tab,
        function_declaration=(
            "function() { return [...(this.options || [])].map((o, i) => "
            "({index: i, value: o.value, label: (o.label || o.textContent || '').trim()})); }"
        ),
        object_id=remote_obj.object_id,
        return_by_value=True,
    )
    return list(obj.value) if obj and isinstance(obj.value, list) else []


async def _set_select_value(tab: uc.Tab, remote_obj: Any, wanted: str) -> str:
    """Choose a <select> option by value, then by visible label, then by index.

    Matching only the value attribute meant an agent had to guess it, and the
    failure said nothing about what was actually on offer.
    """
    import nodriver.cdp.runtime as cdp_runtime

    result = await _call_function_on(
        tab,
        function_declaration=(
            "function(want) {"
            " const opts = [...(this.options || [])];"
            " let opt = opts.find(o => o.value === want);"
            " let how = 'value';"
            " if (!opt) { opt = opts.find(o => (o.label || o.textContent || '').trim() === want);"
            "             how = 'label'; }"
            " if (!opt && /^\\d+$/.test(want) && opts[+want]) { opt = opts[+want]; how = 'index'; }"
            " if (!opt) return {ok: false};"
            " this.value = opt.value;"
            " this.dispatchEvent(new Event('input', {bubbles: true}));"
            " this.dispatchEvent(new Event('change', {bubbles: true}));"
            " return {ok: this.value === opt.value, how: how, value: opt.value,"
            "         label: (opt.label || opt.textContent || '').trim()}; }"
        ),
        object_id=remote_obj.object_id,
        arguments=[cdp_runtime.CallArgument(value=wanted)],
        return_by_value=True,
    )
    info = result.value if result and isinstance(result.value, dict) else {}
    if not info.get("ok"):
        options = await _select_options(tab, remote_obj)
        shown = ", ".join(f"{o['value']!r} ({o['label']})" for o in options[:15]) or "(none)"
        more = f" and {len(options) - 15} more" if len(options) > 15 else ""
        raise RuntimeError(
            f"no option matching {wanted!r} in this <select>. Available: {shown}{more}."
        )
    if info.get("how") == "value":
        return ""
    return f" (matched the option by {info['how']}: value={info['value']!r})"


async def _fill_element(tab: uc.Tab, uid: str, value: str) -> str:
    """Fill one input, textarea, select or contenteditable by uid.

    Clearing a field before typing (``value = ''`` plus an input event) makes a
    framework-controlled input re-render, and the focus goes with the node that
    was replaced. Every keystroke after that lands nowhere, leaving the field
    empty while the call still looks like it worked. So the existing content is
    selected and typed over instead, which is also what a person does.

    The result is read back and compared. If the value did not actually land,
    this raises rather than reporting a success the caller cannot verify.
    """
    import nodriver.cdp.runtime as cdp_runtime
    import nodriver.cdp.input_ as cdp_input

    remote_obj = await _resolve_uid(tab, uid)

    # A uid can land on a text node rather than an element. Everything below
    # needs an element, and without this the first property access fails with a
    # TypeError that says nothing about the real problem.
    element = await _call_function_on(
        tab,
        function_declaration="function() { return this.nodeType === 3 ? this.parentElement : this; }",
        object_id=remote_obj.object_id,
    )
    if element is not None and getattr(element, "object_id", None):
        remote_obj = element

    probe = await _call_function_on(
        tab,
        function_declaration=_PROBE_FIELD,
        object_id=remote_obj.object_id,
        return_by_value=True,
    )
    info = probe.value if probe and isinstance(probe.value, dict) else None
    if not info:
        raise RuntimeError(
            f"uid={uid} is not an element that can be filled. Take a fresh "
            "take_snapshot and use the uid of the input, textarea, select or "
            "editable element itself."
        )
    tag = str(info.get("tag") or "")
    field_type = str(info.get("type") or "")

    if info.get("disabled"):
        raise RuntimeError(
            f"uid={uid} is disabled, so nothing can be entered into it. The page "
            "usually enables it in response to another field."
        )

    # A checkbox is not a text field. The select-and-type path used to run on one
    # anyway, which typed the value into whatever had focus — the previously
    # filled field in a fill_form — while the read-back compared el.value, which
    # a checkbox never changes, so it reported success.
    if tag == "input" and field_type in _NOT_FILLABLE:
        better = _NOT_FILLABLE[field_type]
        hint = f" Use {better} instead." if better else ""
        raise RuntimeError(
            f"uid={uid} is an <input type={field_type}>, which holds no text.{hint}"
        )

    if tag == "select":
        return await _set_select_value(tab, remote_obj, value)

    if tag == "input" and field_type in _SCRIPTED_VALUE_TYPES:
        await _call_function_on(
            tab,
            function_declaration=(
                "function(val) { this.focus(); this.value = val;"
                " this.dispatchEvent(new Event('input', {bubbles: true}));"
                " this.dispatchEvent(new Event('change', {bubbles: true})); }"
            ),
            object_id=remote_obj.object_id,
            arguments=[cdp_runtime.CallArgument(value=value)],
            return_by_value=True,
        )
        await tab
        got = await _read_field(tab, remote_obj, field_type)
        if got != value:
            raise RuntimeError(
                f"the {field_type} input did not accept {value!r}; it now holds "
                f"{got!r}. These inputs need their wire format, not what is "
                "displayed — a date wants YYYY-MM-DD, a time HH:MM, a colour #rrggbb."
            )
        return (
            f" (set as a value on the {field_type} input rather than typed; the page"
            " saw input and change events, but no keystrokes)"
        )

    await _call_function_on(
        tab,
        function_declaration=_SELECT_CONTENTS,
        object_id=remote_obj.object_id,
        return_by_value=True,
    )
    for char in value:
        await tab.send(cdp_input.dispatch_key_event(type_="keyDown", text=char))
        await tab.send(cdp_input.dispatch_key_event(type_="keyUp", text=char))
    await tab

    def _matches(got: str) -> bool:
        return got.strip() == value.strip() if tag == "contenteditable" else got == value

    if _matches(await _read_field(tab, remote_obj, field_type)):
        return ""

    # Synthesised key events were dropped. Insert the text as a single edit,
    # which rich-text and some framework-managed fields accept instead.
    await _call_function_on(
        tab,
        function_declaration=_SELECT_CONTENTS,
        object_id=remote_obj.object_id,
        return_by_value=True,
    )
    await tab.send(cdp_input.insert_text(value))
    await tab

    got = await _read_field(tab, remote_obj, field_type)
    if not _matches(got):
        extra = " It is marked read-only." if info.get("readOnly") else ""
        raise RuntimeError(
            f"the field did not accept the value; it now holds {got!r}.{extra} "
            "It may be read-only or disabled, covered by an overlay, or it "
            "rewrites what is typed (a masked or formatted input)."
        )
    return ""


async def _double_click(tab: uc.Tab, x: float, y: float) -> None:
    """Dispatch a real double-click (click_count 1 then 2) so a dblclick fires.

    Calling mouse_click twice produces two independent click_count=1 clicks and
    never triggers a dblclick event; the click_count must escalate to 2.
    """
    import nodriver.cdp.input_ as cdp_input

    btn = cdp_input.MouseButton("left")
    for count in (1, 2):
        await tab.send(cdp_input.dispatch_mouse_event(
            "mousePressed", x=x, y=y, modifiers=0, button=btn, buttons=1, click_count=count))
        await tab.send(cdp_input.dispatch_mouse_event(
            "mouseReleased", x=x, y=y, modifiers=0, button=btn, buttons=1, click_count=count))


def _all_network_requests() -> list[dict]:
    """All collected network requests: preserved history followed by current."""
    pool: list[dict] = []
    for batch in _preserved_network_requests:
        pool.extend(batch)
    pool.extend(_network_requests)
    return pool


def _all_console_messages() -> list[dict]:
    """All collected console messages: preserved history followed by current."""
    pool: list[dict] = []
    for batch in _preserved_console_messages:
        pool.extend(batch)
    pool.extend(_console_messages)
    return pool


def _any_console_messages() -> bool:
    """Whether anything was ever captured, regardless of collection being on."""
    return bool(_console_messages) or any(_preserved_console_messages)


# Virtual-key codes for modifier keys and a table of common named keys, so
# dispatched key events carry code / windowsVirtualKeyCode / text and behave
# like real key presses (named keys and shortcuts both work).
_MODIFIER_VK: dict[str, int] = {"Control": 17, "Shift": 16, "Alt": 18, "Meta": 91}
_MODIFIER_BITS: dict[str, int] = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}

_NAMED_KEYS: dict[str, dict[str, Any]] = {
    "Enter": {"key": "Enter", "code": "Enter", "vk": 13, "text": "\r"},
    "Tab": {"key": "Tab", "code": "Tab", "vk": 9},
    "Backspace": {"key": "Backspace", "code": "Backspace", "vk": 8},
    "Delete": {"key": "Delete", "code": "Delete", "vk": 46},
    "Escape": {"key": "Escape", "code": "Escape", "vk": 27},
    "ArrowUp": {"key": "ArrowUp", "code": "ArrowUp", "vk": 38},
    "ArrowDown": {"key": "ArrowDown", "code": "ArrowDown", "vk": 40},
    "ArrowLeft": {"key": "ArrowLeft", "code": "ArrowLeft", "vk": 37},
    "ArrowRight": {"key": "ArrowRight", "code": "ArrowRight", "vk": 39},
    "Home": {"key": "Home", "code": "Home", "vk": 36},
    "End": {"key": "End", "code": "End", "vk": 35},
    "PageUp": {"key": "PageUp", "code": "PageUp", "vk": 33},
    "PageDown": {"key": "PageDown", "code": "PageDown", "vk": 34},
    "Space": {"key": " ", "code": "Space", "vk": 32, "text": " "},
}


def _key_descriptor(name: str) -> dict[str, Any]:
    """Resolve a key name to CDP dispatch fields (key/code/vk/text)."""
    if name in _NAMED_KEYS:
        return dict(_NAMED_KEYS[name])
    if len(name) == 1:
        ch = name
        code = None
        vk = 0
        if ch.isalpha():
            code = f"Key{ch.upper()}"
            vk = ord(ch.upper())
        elif ch.isdigit():
            code = f"Digit{ch}"
            vk = ord(ch)
        return {"key": ch, "code": code, "vk": vk, "text": ch}
    # Unknown multi-char key name — pass through as the key value.
    return {"key": name, "code": None, "vk": 0}


def _timeout_seconds(timeout_ms: int) -> float | None:
    """Convert MCP timeout milliseconds to asyncio seconds."""
    return timeout_ms / 1000 if timeout_ms and timeout_ms > 0 else None


async def _await_with_timeout(awaitable: Any, timeout_ms: int, action: str) -> Any:
    """Await an operation with an optional MCP-style timeout."""
    timeout_s = _timeout_seconds(timeout_ms)
    try:
        if timeout_s is None:
            return await awaitable
        return await asyncio.wait_for(awaitable, timeout=timeout_s)
    except asyncio.TimeoutError as exc:
        raise TimeoutError(f"{action} timed out after {timeout_ms}ms") from exc


async def _wait_for_target(browser: uc.Browser, target_id: Any, timeout_ms: int) -> uc.Tab:
    """Wait for a newly created target to appear in nodriver's tab inventory."""
    timeout_s = _timeout_seconds(timeout_ms) or 10.0
    loop = asyncio.get_running_loop()
    start = loop.time()

    while loop.time() - start < timeout_s:
        for tab in browser.tabs:
            if tab.target_id == target_id:
                tab._browser = browser
                return tab
        # A target created through CDP directly is not in nodriver's inventory
        # until something refreshes it; without this the loop can only time out.
        try:
            await browser.update_targets()
        except Exception:
            pass
        await asyncio.sleep(0.1)

    raise TimeoutError(f"New page did not appear within {int(timeout_s * 1000)}ms")


def _resolve_device_preset(device: str) -> dict[str, Any] | None:
    """Resolve a device preset by canonical name or alias."""
    normalized = device.strip().lower().replace("-", "_").replace(" ", "_")
    for name, preset in _DEVICE_PRESETS.items():
        aliases = {
            alias.strip().lower().replace("-", "_").replace(" ", "_")
            for alias in {name, *preset.get("aliases", [])}
        }
        if normalized in aliases:
            return {"name": name, **preset}
    return None


def _build_user_agent_metadata(metadata: dict[str, Any]) -> Any:
    """Build CDP user-agent metadata from a plain dict."""
    import nodriver.cdp.emulation as cdp_emu

    return cdp_emu.UserAgentMetadata(
        platform=metadata["platform"],
        platform_version=metadata["platform_version"],
        architecture=metadata["architecture"],
        model=metadata["model"],
        mobile=metadata["mobile"],
        form_factors=metadata.get("form_factors"),
    )


async def _apply_emulation(
    tab: uc.Tab,
    *,
    network_conditions: str = "",
    cpu_throttling_rate: float = 0,
    geolocation: str | None = None,
    user_agent: str | None = None,
    user_agent_platform: str = "",
    user_agent_metadata: Any = None,
    accept_language: str = "",
    color_scheme: str = "",
    viewport: str = "",
) -> list[str]:
    """Apply emulation settings and return a human-readable summary."""
    results = []

    if network_conditions:
        import nodriver.cdp.network as cdp_net

        presets = {
            "offline": {"offline": True, "latency": 0, "download": 0, "upload": 0},
            "slow 3g": {"offline": False, "latency": 2000, "download": 50000, "upload": 50000},
            "fast 3g": {"offline": False, "latency": 563, "download": 180000, "upload": 84375},
            "slow 4g": {"offline": False, "latency": 150, "download": 400000, "upload": 150000},
            "fast 4g": {"offline": False, "latency": 50, "download": 1500000, "upload": 750000},
        }
        p = presets.get(network_conditions.lower(), presets.get("fast 3g"))
        await tab.send(cdp_net.emulate_network_conditions(
            offline=p["offline"],
            latency=p["latency"],
            download_throughput=p["download"],
            upload_throughput=p["upload"],
        ))
        results.append(f"network={network_conditions}")

    if cpu_throttling_rate and cpu_throttling_rate > 1:
        import nodriver.cdp.emulation as cdp_emu

        await tab.send(cdp_emu.set_cpu_throttling_rate(rate=cpu_throttling_rate))
        results.append(f"cpu_throttle={cpu_throttling_rate}x")

    if geolocation is not None:
        import nodriver.cdp.emulation as cdp_emu

        if geolocation:
            try:
                parts = geolocation.split(",")
                lat, lng = float(parts[0]), float(parts[1])
            except (ValueError, IndexError):
                raise ValueError(
                    f"Invalid geolocation '{geolocation}'. Expected 'latitude,longitude'."
                )
            await tab.send(cdp_emu.set_geolocation_override(latitude=lat, longitude=lng, accuracy=1.0))

            # The override alone is not enough: the page still has to be allowed
            # to ask. Without the grant, permissions.query stays "prompt" and
            # getCurrentPosition fires neither callback — it waits on a
            # permission bubble no agent can answer, so the page hangs for good
            # rather than failing. Granting makes the coordinates actually
            # reachable, which is the only reason to set them.
            try:
                import nodriver.cdp.browser as cdp_browser

                origin = await _eval_value(tab, "window.location.origin")
                await tab.send(cdp_browser.set_permission(
                    permission=cdp_browser.PermissionDescriptor(name="geolocation"),
                    setting=cdp_browser.PermissionSetting.GRANTED,
                    origin=origin if isinstance(origin, str) and origin.startswith("http") else None,
                ))
                results.append(f"geolocation={lat},{lng} (permission granted)")
            except Exception:
                results.append(
                    f"geolocation={lat},{lng} (permission NOT granted — the page may "
                    "hang on getCurrentPosition)"
                )
        else:
            await tab.send(cdp_emu.clear_geolocation_override())
            results.append("geolocation=reset")

    if user_agent is not None:
        import nodriver.cdp.network as cdp_net

        ua_key = _target_key(tab)
        if user_agent:
            # Carry forward whatever is already overridden. setUserAgentOverride
            # replaces the lot, so sending a UA alone would drop the client
            # hints and platform a device preset had established.
            previous = dict(_ua_override_state.get(ua_key, {})) if ua_key else {}
            kwargs: dict[str, Any] = {**previous, "user_agent": user_agent}
            if accept_language:
                kwargs["accept_language"] = accept_language
            if user_agent_platform:
                kwargs["platform"] = user_agent_platform
            if user_agent_metadata is not None:
                kwargs["user_agent_metadata"] = user_agent_metadata
            await tab.send(cdp_net.set_user_agent_override(**kwargs))
            if ua_key:
                _ua_override_state[ua_key] = kwargs
            results.append("user_agent set")
            if user_agent_metadata is not None:
                results.append("ua_client_hints set")
            elif previous.get("user_agent_metadata") is not None:
                results.append("ua_client_hints kept")
        else:
            await tab.send(cdp_net.set_user_agent_override(user_agent=""))
            if ua_key:
                _ua_override_state.pop(ua_key, None)
            results.append("user_agent reset")

    if color_scheme and color_scheme != "auto":
        import nodriver.cdp.emulation as cdp_emu

        await tab.send(cdp_emu.set_emulated_media(
            features=[cdp_emu.MediaFeature(name="prefers-color-scheme", value=color_scheme)]
        ))
        results.append(f"color_scheme={color_scheme}")
    elif color_scheme == "auto":
        import nodriver.cdp.emulation as cdp_emu

        await tab.send(cdp_emu.set_emulated_media(features=[]))
        results.append("color_scheme=auto (reset)")

    if viewport:
        import nodriver.cdp.emulation as cdp_emu

        try:
            parts = viewport.split(",")
            dims = parts[0].split("x")
            w, h = int(dims[0]), int(dims[1])
            dpr = float(dims[2]) if len(dims) > 2 else 1.0
        except (ValueError, IndexError):
            raise ValueError(
                f"Invalid viewport '{viewport}'. Expected "
                "'widthxheightxdpr[,mobile][,touch][,landscape]'."
            )
        flags = {f.strip().lower() for f in parts[1:] if f.strip()}
        vp_key = _target_key(tab)
        # Absent flags mean "leave alone", not "switch off". Resizing after
        # emulate_device used to silently strip touch and the mobile flag,
        # leaving a phone-sized viewport that reports maxTouchPoints 0 — which
        # is both wrong for the site and a fingerprint contradiction. Turning
        # them off is now explicit.
        if "touch" in flags:
            touch = True
        elif "notouch" in flags:
            touch = False
        else:
            touch = bool(vp_key) and vp_key in _touch_emulated_targets
        if "mobile" in flags:
            mobile = True
        elif "nomobile" in flags:
            mobile = False
        else:
            mobile = bool(vp_key) and vp_key in _mobile_emulated_targets
        landscape = "landscape" in flags
        orientation = cdp_emu.ScreenOrientation(
            type_="landscapePrimary" if landscape else "portraitPrimary",
            angle=90 if landscape else 0,
        )
        await tab.send(cdp_emu.set_device_metrics_override(
            width=w,
            height=h,
            device_scale_factor=dpr,
            mobile=mobile,
            screen_width=w,
            screen_height=h,
            screen_orientation=orientation,
        ))
        await tab.send(cdp_emu.set_touch_emulation_enabled(
            enabled=touch,
            max_touch_points=5 if touch else None,
        ))
        await tab.send(cdp_emu.set_emit_touch_events_for_mouse(
            enabled=touch,
            configuration="mobile" if mobile else "desktop",
        ))
        key = _target_key(tab)
        if key:
            if touch:
                _touch_emulated_targets.add(key)
            else:
                _touch_emulated_targets.discard(key)
            if mobile:
                _mobile_emulated_targets.add(key)
            else:
                _mobile_emulated_targets.discard(key)
        results.append(f"viewport={viewport}")
        results.append(f"touch={'on' if touch else 'off'}")
        results.append(f"mobile={'on' if mobile else 'off'}")

    return results


async def _match_real_chrome_version(tab: uc.Tab, user_agent: str) -> str:
    """Put the running browser's Chrome version into a preset's user agent.

    The presets ship a fixed version, but Chrome fills navigator.userAgentData
    from the real build — so a preset written against Chrome 150 announced
    "Chrome/150" in the UA string while its own client hints said 151. Comparing
    the two is one line of JavaScript and a reliable tell, on a server whose whole
    point is not standing out. Anything the browser cannot be talked out of has to
    be matched rather than contradicted.
    """
    if "Chrome/" not in user_agent:
        return user_agent  # Safari-shaped presets carry no Chrome token
    try:
        real = str(await _evaluate_value(tab, "navigator.userAgent") or "")
        match = re.search(r"Chrome/(\d+\.\d+\.\d+\.\d+)", real)
        if not match:
            return user_agent
        return re.sub(r"Chrome/\d+\.\d+\.\d+\.\d+", f"Chrome/{match.group(1)}", user_agent)
    except Exception:
        return user_agent


async def _apply_device_preset(tab: uc.Tab, device: str) -> list[str]:
    """Apply a named device preset to a tab."""
    resolved = _resolve_device_preset(device)
    if resolved is None:
        supported = ", ".join(sorted(_DEVICE_PRESETS))
        raise ValueError(f"Unknown device preset '{device}'. Supported presets: {supported}")

    metadata = _build_user_agent_metadata(resolved["metadata"]) if resolved.get("metadata") else None
    user_agent = await _match_real_chrome_version(tab, resolved["user_agent"])
    results = await _apply_emulation(
        tab,
        user_agent=user_agent,
        user_agent_platform=resolved["platform"],
        user_agent_metadata=metadata,
        accept_language=resolved.get("accept_language", ""),
        viewport=resolved["viewport"],
    )
    results.insert(0, f"device={resolved['name']}")
    return results


async def _reset_emulation(tab: uc.Tab) -> list[str]:
    """Reset emulation overrides on the current tab back to browser defaults."""
    import nodriver.cdp.emulation as cdp_emu
    import nodriver.cdp.network as cdp_net

    results = []

    await tab.send(
        cdp_net.emulate_network_conditions(
            offline=False,
            latency=0,
            download_throughput=-1,
            upload_throughput=-1,
        )
    )
    results.append("network=reset")

    await tab.send(cdp_emu.set_cpu_throttling_rate(rate=1))
    results.append("cpu_throttle=reset")

    await tab.send(cdp_emu.clear_geolocation_override())
    results.append("geolocation=reset")

    await tab.send(cdp_net.set_user_agent_override(user_agent=""))
    results.append("user_agent=reset")

    await tab.send(cdp_emu.set_emulated_media(features=[]))
    results.append("color_scheme=reset")

    await tab.send(cdp_emu.clear_device_metrics_override())
    results.append("viewport=reset")

    await tab.send(cdp_emu.reset_page_scale_factor())
    results.append("page_scale=reset")

    await tab.send(cdp_emu.set_touch_emulation_enabled(enabled=False))
    await tab.send(cdp_emu.set_emit_touch_events_for_mouse(enabled=False))
    _touch_emulated_targets.discard(_target_key(tab))
    _mobile_emulated_targets.discard(_target_key(tab))
    _ua_override_state.pop(_target_key(tab), None)
    results.append("touch=reset")

    return results


async def _open_new_tab(
    browser: uc.Browser,
    *,
    url: str,
    background: bool,
    isolated_context: str,
    timeout: int,
) -> uc.Tab:
    """Open a new tab, optionally inside a named isolated browser context."""
    if isolated_context:
        import nodriver.cdp.target as cdp_target

        ctx = _named_browser_contexts.get(isolated_context)
        if ctx is None:
            ctx = await _await_with_timeout(
                # Browser subclasses Connection, so it sends CDP itself.
                # browser.connection is initialised to None by nodriver and never
                # assigned, so reaching through it raises AttributeError every time.
                browser.send(cdp_target.create_browser_context(dispose_on_detach=False)),
                timeout,
                f"Create isolated context '{isolated_context}'",
            )
            _named_browser_contexts[isolated_context] = ctx

        target_id = await _await_with_timeout(
            browser.send(
                cdp_target.create_target(
                    url=url,
                    browser_context_id=ctx,
                    background=background,
                    # for_tab=True asks for a target of type "tab", which
                    # browser.tabs filters out — _wait_for_target would then
                    # never find it and always time out.
                )
            ),
            timeout,
            "Create new page target",
        )
        tab = await _wait_for_target(browser, target_id, timeout)
        await _await_with_timeout(tab, timeout, "Wait for new page")
        return tab

    tab = await _await_with_timeout(browser.get(url, new_tab=True), timeout, "Open new page")
    await _await_with_timeout(tab, timeout, "Wait for new page")
    return tab


async def _frame_list(tab: uc.Tab) -> list[dict]:
    """Flatten the page's frame tree, main frame first.

    Everything frame-aware in the server is built on this. Chrome's own AX tree
    call stops at the frame boundary, so a page's payment field, consent wall or
    embedded editor was simply unreachable — a snapshot showed a bare Iframe node
    and nothing inside it.
    """
    import nodriver.cdp.page as cdp_page

    tree = await tab.send(cdp_page.get_frame_tree())
    frames: list[dict] = []

    def walk(node: Any, depth: int, parent: str) -> None:
        frame = getattr(node, "frame", None)
        if frame is None:
            return
        frame_id = str(getattr(frame, "id_", "") or "")
        frames.append({
            "index": len(frames),
            "frame_id": frame_id,
            "url": getattr(frame, "url", "") or "",
            "name": getattr(frame, "name", "") or "",
            "depth": depth,
            "parent": parent,
            # The document generation. Chrome recycles backendNodeIds within a
            # frame, so frame+node alone cannot tell one document from the next
            # — a reload hands a fresh element the id an old one had. Snapshot
            # uid stability keys on this so a uid can never survive into a
            # document the agent never saw.
            "loader_id": str(getattr(frame, "loader_id", "") or ""),
        })
        for child in (getattr(node, "child_frames", None) or []):
            walk(child, depth + 1, frame_id)

    walk(tree, 0, "")
    return frames


async def _resolve_frame(tab: uc.Tab, frame: str) -> tuple[str, str]:
    """Turn a frame index or id into (frame_id, url), or raise with the choices."""
    frames = await _frame_list(tab)
    wanted = (frame or "").strip()
    if wanted.isdigit():
        idx = int(wanted)
        if idx < len(frames):
            return frames[idx]["frame_id"], frames[idx]["url"]
    else:
        for entry in frames:
            if entry["frame_id"] == wanted or (entry["name"] and entry["name"] == wanted):
                return entry["frame_id"], entry["url"]
    listing = "; ".join(f"{f['index']}={f['url'][:60] or f['name'] or '(blank)'}" for f in frames)
    raise RuntimeError(
        f"no frame matching {frame!r}. This page has {len(frames)}: {listing}. "
        "Pass the index, the frame id or its name."
    )


@tool(title="List frames", read_only=True)
async def list_frames() -> str:
    """List the page's frames, so their content can be reached at all.

    Chrome's accessibility tree stops at a frame boundary, and
    document.querySelector never crosses one, so anything inside an iframe —
    payment fields, consent walls, embedded editors, CAPTCHA widgets — is
    invisible to take_snapshot and query_selector by default.

    Index 0 is always the main frame. Pass an index or frame id as the `frame`
    argument of get_page_content, query_selector, evaluate_script,
    wait_for_selector or take_snapshot to work inside one.
    """
    tab = await _active_tab()
    try:
        frames = await _frame_list(tab)
    except Exception as e:
        raise ToolFailure(f"Listing frames: {e}")
    if len(frames) == 1:
        return "1 frame (the main document); this page has no iframes."
    lines = [f"{len(frames)} frames:"]
    for f in frames:
        indent = "  " * f["depth"]
        name = f' name="{f["name"]}"' if f["name"] else ""
        label = " (main frame)" if f["depth"] == 0 else ""
        lines.append(f"  [{f['index']}] {indent}{f['url'] or '(blank)'}{name}{label}")
    return "\n".join(lines)


async def _navigate_same_tab(tab: uc.Tab, target_url: str) -> str:
    """Navigate this tab over CDP, without nodriver's re-attach.

    Tab.get() delegates to Browser.get(), which navigates the *first* page target
    rather than self, and then calls connection.attach() again. That mints a brand
    new CDP session for the same target and never detaches the old one, so every
    domain this server enabled belongs to a stranded session while commands go to
    a session where nothing was ever enabled. Tracing.end answered "Tracing is not
    started", Network.getResponseBody could not find any request, and every
    reset/clear/disable call wrote into the orphan.

    Page.navigate resolves once the navigation has committed or failed, so the
    document is already the new one by the time this returns, and errorText and
    isDownload — both discarded by nodriver — become visible.

    Returns a note to append to the tool's answer, or "".
    """
    import nodriver.cdp.page as cdp_page

    frame_id, loader_id, error_text, is_download = await tab.send(
        cdp_page.navigate(url=target_url)
    )
    if is_download:
        return " (the URL was a download, not a page; the tab did not change)"
    if error_text:
        # Chrome reports an HTTP error status with no body as a navigation
        # failure, but the navigation committed and the page is readable — a 404
        # page is a page. Only a transport-level failure means there is nothing
        # there, and that is what deserves to be an error.
        if "ERR_HTTP_RESPONSE_CODE_FAILURE" in error_text:
            return (
                " (no page was loaded: the server answered with an HTTP error status"
                " and an empty body, so Chrome showed its own error page. An error"
                " status that does come with a body renders normally.)"
            )
        raise RuntimeError(f"navigation failed: {error_text}")

    # Wait for the new document to be usable, but never for its subresources: a
    # page with one hanging image is still readable, and blocking on the load
    # event would turn a two-second call into a thirty-second one.
    loop = asyncio.get_running_loop()
    start = loop.time()
    while loop.time() - start < 5.0:
        try:
            state = await _evaluate_value(tab, "document.readyState")
        except Exception:
            state = None
        if state in ("interactive", "complete"):
            break
        await asyncio.sleep(0.05)
    return ""


async def _refresh_targets(browser: uc.Browser) -> None:
    """Refresh CDP target info (url/title) so it isn't stale right after a nav."""
    try:
        await browser.update_targets()
    except Exception:
        pass


async def _format_pages() -> str:
    """Format the pages list for appending to navigation responses."""
    browser = await _get_browser()
    await _refresh_targets(browser)
    lines = ["\nOpen pages:"]
    for i, tab in enumerate(browser.tabs):
        url = tab.target.url or "about:blank"
        title = tab.target.title or ""
        lines.append(f"  [{i}] {url} — {title}")
    return "\n".join(lines)


def _safe_profile_name(name: str) -> str:
    """Sanitize a profile name to a safe directory name."""
    return "".join(c for c in (name or "").strip() if c.isalnum() or c in "-_")


async def _close_browser_and_profile(b: uc.Browser) -> None:
    """Shut a browser down completely, waiting for each step to finish.

    nodriver's own Browser.stop() schedules the connection close as a
    fire-and-forget task and terminates Chrome in the same breath, then leaves
    the temp profile to an atexit handler. Neither survives a process that is
    killed rather than asked to exit — which is exactly how an MCP server ends
    when its client restarts. Measured: Chrome lives on as orphaned processes
    and its profile stays behind, several hundred MB at a time.

    Doing it here means the browser is really gone by the time this returns.
    """
    # 0. Ask Chrome to shut itself down before anything is forced. Step 2 below
    #    calls proc.terminate(), which on Windows is TerminateProcess — no exit
    #    handlers, no flush. Chrome keeps cookies in memory and commits them
    #    lazily, so a profile switched away from shortly after a login came back
    #    with an empty cookie jar: the login gone, while localStorage (a
    #    different backend, written eagerly) survived and made it look like the
    #    profile had worked. Browser.close lets it write and exit on its own.
    proc_handle = getattr(b, "_process", None)
    # nodriver 0.50.x makes Browser itself a Connection; .connection remains
    # None. Using only that legacy attribute skipped graceful shutdown and
    # TerminateProcess discarded the latest session/cookies on Windows.
    main_conn = getattr(b, "connection", None)
    if main_conn is None and callable(getattr(b, "send", None)):
        main_conn = b
    if main_conn is not None and getattr(main_conn, "socket", None) is not None:
        try:
            import nodriver.cdp.browser as cdp_browser

            await asyncio.wait_for(main_conn.send(cdp_browser.close()), timeout=5)
        except Exception:
            pass
        if proc_handle is not None:
            try:
                await asyncio.wait_for(proc_handle.wait(), timeout=10)
            except Exception:
                pass

    # 1. Close the CDP websockets we hold, awaited rather than scheduled. Tabs
    #    first: each is its own connection, and a live one keeps Chrome busy.
    connections = [t for t in (getattr(b, "tabs", None) or [])]
    main = main_conn
    if main is not None:
        connections.append(main)
    for conn in connections:
        try:
            await asyncio.wait_for(conn.aclose(), timeout=5)
        except Exception:
            pass

    # 2. Terminate Chrome and wait for the process to actually be gone, so the
    #    profile below is not still held open when we try to remove it.
    proc = getattr(b, "_process", None)
    if proc is not None and proc.returncode is None:
        for signal_it in (proc.terminate, proc.kill):
            try:
                signal_it()
                await asyncio.wait_for(proc.wait(), timeout=10)
                break
            except asyncio.TimeoutError:
                continue
            except Exception:
                break

    # 3. Remove the throwaway profile. A persistent one the user chose is theirs
    #    to keep, and uses_custom_data_dir is how nodriver tells them apart.
    config = getattr(b, "config", None)
    if config is not None and not getattr(config, "uses_custom_data_dir", True):
        path = str(getattr(config, "user_data_dir", "") or "")
        if path:
            for attempt in range(8):
                try:
                    shutil.rmtree(path)
                    break
                except FileNotFoundError:
                    break
                except OSError:
                    # Chrome releases its files asynchronously on Windows; the
                    # same race delete_profile had. nodriver gives up after
                    # 0.75s, which is where the leftovers come from.
                    await asyncio.sleep(0.25 * (attempt + 1))
            else:
                logger.warning("could not remove temp profile %s", path)
            # Release the claim only once the directory is really gone. Dropping
            # it while the directory is still stuck would hide it from the sweep
            # that exists to catch exactly that case.
            if not os.path.exists(path):
                _release_temp_profile(path)

    # 4. Drop it from nodriver's registry so its atexit handler does not repeat
    #    all of the above against a browser that is already gone.
    try:
        from nodriver.core.util import __registered__instances__

        __registered__instances__.discard(b)
    except Exception:
        pass


async def _stop_browser() -> bool:
    """Stop the running browser (if any) and reset per-browser state, keeping the
    selected profile. Returns True if a browser was actually running.

    A browser we attached to is only detached from, never stopped: it belongs to
    the user, it holds their session, and closing it because a tool wanted a
    restart would be indefensible.
    """
    global _browser, _selected_target_id
    attached = _connect_target() is not None
    # Same reason as in _get_browser: .stopped is meaningless for a browser we
    # did not spawn, so an attached one counts as running whenever we hold it.
    was_running = _browser is not None and (attached or not _browser.stopped)
    # Its connection dies with the browser; finish it first, so what it wrote is
    # indexed and the reason it ended is on record for the next status call.
    await _end_body_capture("the browser was closed")
    if _browser is not None and not attached:
        try:
            await _close_browser_and_profile(_browser)
        except Exception:
            logger.warning("clean shutdown failed, falling back", exc_info=True)
            try:
                _browser.stop()
            except Exception:
                pass
    _browser = None
    _selected_target_id = None
    _network_markers.clear()
    _marked_tab_counts.clear()
    _network_collection_enabled_tabs.clear()
    _console_collection_enabled_tabs.clear()
    _named_browser_contexts.clear()
    return was_running


async def _restart_browser_with(profile_dir: str | None, profile_name: str | None) -> None:
    """Select a profile and drop the current browser so the next tool call
    relaunches Chrome with it. Any open pages are closed.

    Choosing a profile means launching our own browser, so this also leaves any
    attached browser behind. The detach has to happen first, while we still know
    the browser is not ours to close.
    """
    global _selected_profile_dir, _selected_profile_name
    global _connect_host, _connect_port, _connect_disabled
    await _stop_browser()
    _connect_host = _connect_port = None
    _connect_disabled = True
    _selected_profile_dir = profile_dir
    _selected_profile_name = profile_name


# ---------------------------------------------------------------------------
# Tools (aligned with chrome-devtools-mcp interface)
# ---------------------------------------------------------------------------

@tool(title="Bypass insecure-connection warning", open_world=True)
async def bypass_insecure_warning() -> str:
    """Click through Chrome's "Your connection is not private" interstitial.

    Use this when a navigation lands on an SSL/certificate warning page (expired
    or self-signed certificate, hostname mismatch) instead of the site itself —
    the snapshot then shows a warning page rather than the expected content.
    This performs the Advanced -> Proceed click for you.

    Has no effect on any other kind of page.
    """
    tab = await _active_tab()
    await tab.bypass_insecure_connection_warning()
    return "Bypassed insecure connection warning."


@tool(title="Solve Cloudflare challenge", open_world=True)
async def cf_verify() -> str:
    """Attempt to solve a Cloudflare "Verify you are human" challenge.

    Use when a page is stuck on a Cloudflare interstitial — a checkbox widget,
    or "Checking your browser before accessing". Drives nodriver's built-in
    verification bypass, which locates the checkbox visually and clicks it.

    Needs opencv, which is an optional extra: install nodriver-mcp[cf], or this
    reports that it is missing rather than failing obscurely. Many challenges
    clear by themselves after a few seconds, so wait_for(["some text from the
    real page"]) is worth trying first — and this says so when it looks at the
    page and finds no challenge at all.
    """
    if importlib.util.find_spec("cv2") is None:
        raise ToolFailure(
            "cf_verify needs opencv, which is not installed. Install it with "
            "`pip install nodriver-mcp[cf]` (or `pip install opencv-python`). "
            "Everything else in this server works without it — and a Cloudflare "
            "interstitial often clears on its own, so try "
            'wait_for(["text from the real page"]) first.'
        )

    tab = await _active_tab()
    try:
        state = await _evaluate_value(tab, (
            "(() => {"
            " const t = (document.title || '').toLowerCase();"
            " if (t.includes('just a moment') || t.includes('attention required')) return 'challenge';"
            " if (document.querySelector('iframe[src*=\"challenges.cloudflare.com\"]')) return 'challenge';"
            " if (document.querySelector('#cf-chl-widget, .cf-turnstile, #challenge-form')) return 'challenge';"
            " return 'none'; })()"
        ))
    except Exception:
        state = "unknown"
    if state == "none":
        return (
            "No Cloudflare challenge is on this page — nothing to verify. If the "
            "page still looks wrong, read it with get_page_content: a block page "
            "that is not Cloudflare's needs a different answer."
        )

    # nodriver's verify_cf writes its screenshot and template into the process
    # working directory, which for an stdio MCP server is the client's — often
    # read-only, and never somewhere we should be writing. It swallows the
    # resulting OSError and then fails opaquely, so give it a scratch directory.
    async with _CF_LOCK:
        previous = os.getcwd()
        workdir = tempfile.mkdtemp(prefix="nodriver-cf-")
        try:
            os.chdir(workdir)
            await tab.verify_cf()
            return "Cloudflare verification attempted. Check the page before continuing."
        except Exception as e:
            raise ToolFailure(f"{e}")
        finally:
            try:
                os.chdir(previous)
            except Exception:
                pass
            shutil.rmtree(workdir, ignore_errors=True)


async def _as_element(tab: uc.Tab, remote_obj: Any) -> Any:
    """The element for this object, promoting a text node to its parent.

    A snapshot uid can land on a StaticText node, and everything that measures or
    clicks needs an element — without this the caller got
    "this.getBoundingClientRect is not a function", which says nothing about the
    real problem. _fill_element has always done this; the pointer tools had not.
    """
    try:
        promoted = await _call_function_on(
            tab,
            function_declaration=(
                "function() { return this.nodeType === 3 ? this.parentElement : this; }"
            ),
            object_id=remote_obj.object_id,
        )
        if promoted is not None and getattr(promoted, "object_id", None):
            return promoted
    except Exception:
        pass
    return remote_obj


async def _clickable_point(tab: uc.Tab, remote_obj: Any) -> tuple[float, float] | str:
    """A viewport point that really lands on this element, or what is covering it.

    A trusted click is delivered by coordinate, so the box centre is not good
    enough. A sticky header, a cookie banner, or the element's own layout can
    put something else on that exact pixel, and the click then goes to whatever
    is there — while still looking like it worked. So ask the page which element
    is actually hit, and try a few points before giving up.

    Returns (x, y) on success, or a string describing the blocker.

    For an element inside an iframe the hit test necessarily runs in that frame's
    own document, so the point it returns is relative to the frame's viewport
    while CDP input is delivered in the top-level one. The frame's offset is added
    back, or every click into a frame would land somewhere else entirely — and
    report success for it.
    """
    obj = await _call_function_on(
        tab,
        function_declaration=(
            "function() {"
            " const r = this.getBoundingClientRect();"
            " if (!r.width || !r.height) return JSON.stringify({"
            "   reason: 'it has zero size, so it is not rendered'});"
            " const fs = [0.5, 0.25, 0.75, 0.12, 0.88];"
            " let blocker = null;"
            " for (const fy of fs) for (const fx of fs) {"
            "   const x = r.left + r.width * fx, y = r.top + r.height * fy;"
            "   if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) continue;"
            "   const el = document.elementFromPoint(x, y);"
            "   if (el && (el === this || this.contains(el)))"
            "     return JSON.stringify({x, y, rx: r.left, ry: r.top});"
            "   if (el && !blocker) blocker = el;"
            " }"
            " if (!blocker) return JSON.stringify({"
            "   reason: 'it is outside the viewport even after scrolling'});"
            " const cls = (typeof blocker.className === 'string' && blocker.className)"
            "   ? '.' + blocker.className.trim().split(/\\s+/).slice(0, 2).join('.') : '';"
            " return JSON.stringify({reason: 'it is covered by <' + blocker.tagName.toLowerCase()"
            "   + (blocker.id ? '#' + blocker.id : '') + cls + '>'});"
            " }"
        ),
        object_id=remote_obj.object_id,
        return_by_value=True,
    )
    try:
        data = json.loads(obj.value) if obj and obj.value else {}
    except (TypeError, ValueError):
        return "the page did not report a hit point"
    if "x" in data:
        dx, dy = await _frame_offset(
            tab, remote_obj, float(data.get("rx", 0.0)), float(data.get("ry", 0.0))
        )
        return float(data["x"]) + dx, float(data["y"]) + dy
    return str(data.get("reason", "something else is in the way"))


_PROBE_ARM = (
    "() => { globalThis.__ndInput = 0;"
    " if (!globalThis.__ndArmed) {"
    "   globalThis.__ndArmed = true;"
    "   const bump = () => { globalThis.__ndInput = (globalThis.__ndInput || 0) + 1; };"
    "   document.addEventListener('pointerdown', bump, true);"
    "   document.addEventListener('keydown', bump, true);"
    " } return true; }"
)


async def _arm_input_probe(tab: uc.Tab) -> bool:
    """Start counting input events the page receives, invisibly to the page.

    The counter lives in an isolated world, so `window` keeps no trace of it — a
    global on the page would itself be a detection signal on a server whose whole
    point is not standing out. Listeners registered from an isolated world do see
    real DOM events, which is what makes this possible at all.
    """
    try:
        await _evaluate_value(tab, f"({_PROBE_ARM})()", frame="0")
        return True
    except Exception:
        return False


async def _read_input_probe(tab: uc.Tab) -> int | None:
    """How many input events arrived since arming, or None if it could not be read."""
    try:
        value = await _evaluate_value(tab, "globalThis.__ndInput ?? null", frame="0")
        return int(value) if value is not None else None
    except Exception:
        return None


async def _move_mouse(tab: uc.Tab, x: float, y: float, buttons: int = 0) -> None:
    """Move the pointer to (x, y) from wherever it actually is.

    nodriver's Tab.mouse_move interpolates from the viewport origin every single
    time, firing mouseMoved along the whole diagonal — so every menu and tooltip
    on that line opens on the way — and then ends with a mouseReleased, a stray
    mouseup on the target that drag handles, sliders and canvas editors act on.
    """
    import nodriver.cdp.input_ as cdp_input

    key = _target_key(tab)
    last_x, last_y = _pointer_positions.get(key, (x, y))
    button = cdp_input.MouseButton.LEFT if buttons else cdp_input.MouseButton.NONE
    steps = 6 if (abs(x - last_x) + abs(y - last_y)) > 8 else 1
    for i in range(1, steps + 1):
        await tab.send(cdp_input.dispatch_mouse_event(
            "mouseMoved",
            x=last_x + (x - last_x) * i / steps,
            y=last_y + (y - last_y) * i / steps,
            button=button,
            buttons=buttons,
        ))
    _pointer_positions[key] = (x, y)


async def _input_delivery_note(tab: uc.Tab, armed: bool) -> str:
    """A warning when keystrokes were acknowledged but nothing received them.

    A CDP Input ack proves only that the browser queued the event. An occluded
    window, an open JavaScript dialog or a wedged renderer swallow it, and every
    tool here used to report success regardless.
    """
    if not armed:
        return ""
    if await _read_input_probe(tab) != 0:
        return ""
    try:
        dialog = _open_dialogs.get(_target_key(tab))
    except Exception:
        # This only annotates another tool's answer; it must never be the thing
        # that turns a completed action into an error.
        dialog = None
    if dialog:
        return (
            f" — WARNING: nothing reached the page: a {dialog['type']} dialog is open"
            " and blocking it. Call handle_dialog first."
        )
    return (
        " — WARNING: no key event reached the page. The window may be occluded by"
        " another window, a JavaScript dialog may be open, or nothing focusable"
        " has focus. The page is not known to have changed."
    )


async def _focused_description(tab: uc.Tab) -> str:
    """A short label for whatever currently has focus, e.g. 'input#email'.

    type_text types into the focused element and used to say only how many
    characters it sent, so typing into the wrong field — or into a page with
    nothing focused — looked identical to success.
    """
    try:
        return str(await _evaluate_value(tab, (
            "(() => { const el = document.activeElement;"
            " if (!el || el === document.body) return '';"
            " const id = el.id ? '#' + el.id : '';"
            " const name = el.getAttribute && el.getAttribute('name');"
            " return el.tagName.toLowerCase() + id + (!id && name ? '[name=' + name + ']' : ''); })()"
        )) or "")
    except Exception:
        return ""


async def _element_in_frame(tab: uc.Tab, remote_obj: Any) -> bool:
    """Whether this element lives in a child frame rather than the main document.

    Only consulted when a delivery probe saw nothing: events inside an iframe do
    not reach the top document, so silence there is expected and must not be
    reported as a failed click.
    """
    try:
        rect = await _call_function_on(
            tab,
            function_declaration=(
                "function() { const r = this.getBoundingClientRect();"
                " return JSON.stringify([r.left, r.top]); }"
            ),
            object_id=remote_obj.object_id,
            return_by_value=True,
        )
        local = json.loads(rect.value) if rect and rect.value else [0, 0]
        dx, dy = await _frame_offset(tab, remote_obj, float(local[0]), float(local[1]))
        return abs(dx) > 1 or abs(dy) > 1
    except Exception:
        return False


async def _frame_offset(tab: uc.Tab, remote_obj: Any, rx: float, ry: float) -> tuple[float, float]:
    """How far this element's own coordinate space is from the top-level viewport.

    Rather than identifying the element's frame — DOM.describeNode reports a
    frameId only for the <iframe> element itself, never for nodes inside it — this
    measures the shift directly: DOM.getBoxModel answers in top-level coordinates
    for any node, and getBoundingClientRect answered in the element's own
    document. The difference is the offset, whatever the nesting depth, and it is
    zero for a main-frame element, so the same code path serves both.
    """
    import nodriver.cdp.dom as cdp_dom

    try:
        model = await tab.send(cdp_dom.get_box_model(object_id=remote_obj.object_id))
        # border quad is [x1,y1, x2,y2, ...]; the first corner is the top-left.
        quad = model.border
        dx, dy = float(quad[0]) - rx, float(quad[1]) - ry
        # A sub-pixel difference is rounding, not a frame.
        return (dx, dy) if abs(dx) > 1 or abs(dy) > 1 else (0.0, 0.0)
    except Exception:
        # An unshifted click that then reports honestly beats failing every
        # ordinary main-frame click on a box-model hiccup.
        return 0.0, 0.0


async def _cdp_click(tab: uc.Tab, remote_obj: Any, x: float, y: float, dbl_click: bool) -> None:
    """Click through the CDP Input domain — the page sees isTrusted=true."""
    if dbl_click:
        await _double_click(tab, x, y)
    else:
        await tab.mouse_click(x, y)
    await tab


async def _scripted_click(tab: uc.Tab, uid: str, dbl_click: bool) -> None:
    """Click by dispatching an event sequence on the element itself.

    Fallback only. It triggers the same handlers (React included) and cannot
    take the renderer down, but the events carry ``isTrusted=false``, which is
    exactly what bot detection looks at — hence never the default.
    """
    remote_obj = await _resolve_uid(tab, uid)
    dbl_extra = (
        "this.dispatchEvent(new MouseEvent('dblclick', opts));" if dbl_click else ""
    )
    declaration = (
        "function() {"
        " this.scrollIntoView({block: 'center', inline: 'center'});"
        " const opts = {bubbles: true, cancelable: true, composed: true, view: window};"
        " this.dispatchEvent(new PointerEvent('pointerdown', opts));"
        " this.dispatchEvent(new MouseEvent('mousedown', opts));"
        " this.dispatchEvent(new PointerEvent('pointerup', opts));"
        " this.dispatchEvent(new MouseEvent('mouseup', opts));"
        " this.click();"
        f" {dbl_extra}"
        " return true; }"
    )
    await _call_function_on(
        tab,
        function_declaration=declaration,
        object_id=remote_obj.object_id,
        return_by_value=True,
        user_gesture=True,
    )


@tool(title="Click element", open_world=True)
async def click(
    uid: Uid,
    dbl_click: Annotated[
        bool, Field(description="Send a double-click instead of a single click.")
    ] = False,
    if_covered: Annotated[
        Literal["report", "synthetic_click"],
        Field(description=(
            "What to do when something else sits on top of the element, so a real "
            "mouse click at its position would hit that instead. "
            '"report" (the default) does not click at all: it returns an error '
            "naming what is in the way, leaving the page untouched and the session "
            "indistinguishable from a person's. Dismiss the cookie banner, close "
            "the modal or scroll, then click again. "
            '"synthetic_click" dispatches the click on the element directly, which '
            "works through anything — but the page sees `isTrusted=false`, which is "
            "precisely the signal anti-bot systems look for. Choose it when the "
            "overlay cannot be dismissed, or when stealth does not matter on this "
            "site; not as a default."
        )),
    ] = "report",
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Click an element using its uid from find_elements or take_snapshot.

    This is the click you want in almost all cases — prefer it over click_at,
    because a uid survives layout shifts and raw coordinates do not. The element
    is scrolled into view first, so it need not be visible beforehand.

    Sends real CDP input events, so the page sees `isTrusted=true`, which is the
    entire point of an undetected driver. Because those are delivered by
    coordinate, the click is aimed at a point that actually hits the element:
    several points inside it are hit-tested first, since a sticky header or a
    banner can cover the centre. If none of them reach it, `if_covered` decides
    what happens, and the response always says which path was taken.

    Two other situations force the scripted fallback regardless: a touch-emulated
    target, where CDP mouse input can crash the renderer, and a CDP click that
    times out or errors. Every step is bounded at 10s, so a wedged page cannot
    hang the call.

    On "unknown uid", repeat the lookup in the intended tab before retrying.
    """
    import nodriver.cdp.dom as cdp_dom

    tab = await _active_tab()
    if uid not in _uid_to_element:
        raise ToolFailure(f"Clicking uid={uid}: unknown uid. Take a new snapshot first.")
    try:
        remote_obj = await _as_element(tab, await _resolve_uid(tab, uid))
    except ValueError as e:
        raise ToolFailure(f"Clicking uid={uid}: {e}")

    # CDP input is the default: those events arrive as isTrusted, which is the
    # whole point of an undetected driver. Two cases need the scripted
    # fallback instead — a touch-emulated target, where Input.dispatchMouseEvent
    # can take the renderer down, and a page that leaves the CDP call hanging
    # or erroring. Every step is bounded so a wedged page cannot hang the call.
    fallback_reason = ""
    delivered: int | None = None
    if _target_key(tab) in _touch_emulated_targets:
        fallback_reason = "touch-emulated target"
    else:
        # Scroll first: a coordinate click on an element that is off-screen
        # lands wherever those coordinates happen to fall.
        try:
            await tab.send(cdp_dom.scroll_into_view_if_needed(object_id=remote_obj.object_id))
            await tab
        except Exception:
            pass

        point = await _clickable_point(tab, remote_obj)
        if isinstance(point, str):
            if if_covered == "report":
                raise ToolFailure(
                    f"Clicking uid={uid}: {point}, so a real mouse click would land "
                    "somewhere else. Nothing was clicked. Dismiss "
                    "or scroll past whatever is in the way and try again, or pass "
                    'if_covered="synthetic_click" to click it anyway — that works '
                    "through the overlay but the page sees isTrusted=false."
                )
            fallback_reason = point
        else:
            armed = await _arm_input_probe(tab)
            try:
                await asyncio.wait_for(
                    _cdp_click(tab, remote_obj, point[0], point[1], dbl_click),
                    timeout=_CLICK_TIMEOUT_S,
                )
                if armed:
                    delivered = await _read_input_probe(tab)
            except asyncio.TimeoutError:
                fallback_reason = f"CDP input timed out after {_CLICK_TIMEOUT_S:g}s"
            except Exception as e:
                fallback_reason = f"CDP input failed: {e}"

    if fallback_reason:
        try:
            await asyncio.wait_for(
                _scripted_click(tab, uid, dbl_click), timeout=_CLICK_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            raise ToolFailure(
                f"Clicking uid={uid}: {fallback_reason}, and the scripted click "
                f"timed out too after {_CLICK_TIMEOUT_S:g}s (page busy or connection wedged)"
            )
        except Exception as e:
            raise ToolFailure(f"Clicking uid={uid}: {fallback_reason}; scripted click also failed: {e}")

    result = f"Clicked uid={uid}"
    if fallback_reason:
        result += f" (scripted click, page sees isTrusted=false — {fallback_reason})"
    elif delivered == 0:
        # The CDP call was acknowledged, which only proves the browser queued the
        # event. Reporting a click nothing received is the failure mode that costs
        # an agent the most: it continues, and breaks somewhere unrelated later.
        if await _element_in_frame(tab, remote_obj):
            result += (
                " (delivery not verified: the element is inside a frame, and events"
                " there do not reach the top document)"
            )
        else:
            result += (
                " — WARNING: no input event reached the page. The window may be"
                " occluded by another window, a JavaScript dialog may be open, or the"
                " renderer may be busy. Nothing on the page is known to have changed."
            )
    result += await _maybe_snapshot(include_snapshot)
    return result


async def _scripted_click_at(tab: uc.Tab, x: int, y: int, dbl_click: bool) -> None:
    """Scripted click on whatever sits at (x, y). Same caveats as _scripted_click."""
    import nodriver.cdp.runtime as cdp_runtime

    dbl_extra = "el.dispatchEvent(new MouseEvent('dblclick', opts));" if dbl_click else ""
    expression = (
        "(function() {"
        f" const el = document.elementFromPoint({int(x)}, {int(y)});"
        " if (!el) return 'no element at point';"
        f" const opts = {{bubbles: true, cancelable: true, composed: true, view: window,"
        f" clientX: {int(x)}, clientY: {int(y)}}};"
        " el.dispatchEvent(new PointerEvent('pointerdown', opts));"
        " el.dispatchEvent(new MouseEvent('mousedown', opts));"
        " el.dispatchEvent(new PointerEvent('pointerup', opts));"
        " el.dispatchEvent(new MouseEvent('mouseup', opts));"
        " el.click();"
        f" {dbl_extra}"
        " return ''; })()"
    )
    result = await tab.send(cdp_runtime.evaluate(expression=expression, return_by_value=True))
    remote, exc = result if isinstance(result, tuple) else (result, None)
    if exc is not None:
        raise RuntimeError(_format_exception_details(exc))
    if remote is not None and getattr(remote, "value", ""):
        raise RuntimeError(str(remote.value))


@tool(title="Click at coordinates", open_world=True)
async def click_at(
    x: Annotated[
        int,
        Field(description="X coordinate in CSS pixels, relative to the viewport's top-left corner."),
    ],
    y: Annotated[
        int,
        Field(description="Y coordinate in CSS pixels, relative to the viewport's top-left corner."),
    ],
    dbl_click: Annotated[
        bool, Field(description="Send a double-click instead of a single click.")
    ] = False,
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Click a raw viewport coordinate instead of an element.

    Use `click` with a uid whenever the target shows up in a snapshot — it is
    robust against layout shifts, this is not. Coordinates are for surfaces with
    no addressable element: canvases, maps, video players, image hotspots.

    The point must lie inside the current viewport; scroll_page or
    scroll_to_selector first if it does not. Coordinates are in CSS pixels and
    ignore the device pixel ratio, so they match what emulate/resize_page report.

    Same input path as `click`: real CDP events, the same reported scripted
    fallback, the same 10s bound per step.
    """
    tab = await _active_tab()

    async def _cdp() -> None:
        if dbl_click:
            await _double_click(tab, x, y)
        else:
            await tab.mouse_click(x, y)

    fallback_reason = ""
    if _target_key(tab) in _touch_emulated_targets:
        fallback_reason = "touch-emulated target"
    else:
        try:
            await asyncio.wait_for(_cdp(), timeout=_CLICK_TIMEOUT_S)
        except asyncio.TimeoutError:
            fallback_reason = f"CDP input timed out after {_CLICK_TIMEOUT_S:g}s"
        except Exception as e:
            fallback_reason = f"CDP input failed: {e}"

    if fallback_reason:
        try:
            await asyncio.wait_for(
                _scripted_click_at(tab, x, y, dbl_click), timeout=_CLICK_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            raise ToolFailure(
                f"Clicking at ({x}, {y}): {fallback_reason}, and the scripted click "
                f"timed out too after {_CLICK_TIMEOUT_S:g}s (page busy or connection wedged)"
            )
        except Exception as e:
            raise ToolFailure(
                f"Clicking at ({x}, {y}): {fallback_reason}; "
                f"scripted click also failed: {e}"
            )

    result = f"Clicked at ({x}, {y})"
    if fallback_reason:
        result += f" (scripted click, page sees isTrusted=false — {fallback_reason})"
    result += await _maybe_snapshot(include_snapshot)
    return result


@tool(title="Close page", destructive=True)
async def close_page(
    page_id: Annotated[
        int,
        Field(description=(
            "Index of the page to close, as listed by list_pages. -1 (the default) "
            "closes the currently selected page."
        )),
    ] = -1,
) -> str:
    """Close a single browser tab.

    The last remaining tab cannot be closed — use close_browser to shut Chrome
    down entirely. Closing the selected page clears the selection, so subsequent
    tools fall back to the most recently opened tab.

    Returns the remaining open pages, because indices shift when a tab closes:
    re-read them from this response rather than reusing older ones.
    """
    global _selected_target_id
    browser = await _get_browser()
    if len(browser.tabs) <= 1:
        raise ToolFailure("Cannot close the last open page.")
    if page_id == -1:
        tab = await _active_tab()
    else:
        if page_id < 0 or page_id >= len(browser.tabs):
            raise ToolFailure(f"Invalid page_id {page_id}, have {len(browser.tabs)} tabs.")
        tab = browser.tabs[page_id]
    if tab.target and str(tab.target.target_id) == _selected_target_id:
        _selected_target_id = None
    await tab.close()
    pages = await _format_pages()
    return f"Page closed.{pages}"


@tool(title="Close browser", destructive=True)
async def close_browser() -> str:
    """Quit Chrome entirely, closing every tab.

    Unlike close_page (which always keeps one tab alive), this tears down the
    whole browser. Chrome relaunches automatically on the next tool call with
    the currently selected profile, so this is also how you apply pending launch
    flags without switching profiles.

    On an ephemeral temp profile (the default) this discards cookies, logins and
    localStorage — save_session first if you need them back. Persistent profiles
    created with create_profile keep everything.

    It keeps the browser itself. The name, its selected profile and its launch
    flags survive for the next relaunch, so the name goes on counting against the
    12-browser limit. When an agent is finished for good, call shutdown_browser
    instead: it also releases the name.
    """
    attached = _connect_target() is not None
    running = await _stop_browser()
    if attached:
        return (
            "Detached from the running browser, which is still open — it is not "
            "ours to close. The next action reattaches to it; use use_temp_profile "
            "to go back to a browser this server launches itself."
            if running else "Was not attached to a browser."
        )
    return (
        "Browser closed. It will relaunch on the next action. The browser keeps "
        "its name and its slot against the 12-browser limit — use shutdown_browser "
        "to release those too."
        if running else "No browser was running."
    )


@tool(title="Drag and drop", open_world=True)
async def drag(
    from_uid: Annotated[
        str,
        Field(description="uid of the element to pick up, from find_elements or take_snapshot."),
    ],
    to_uid: Annotated[
        str,
        Field(description="uid of the element to drop onto, from find_elements or take_snapshot."),
    ],
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Drag one element onto another (press, move, release).

    Both uids must come from the same take_snapshot. Both ends are scrolled into
    view and hit-tested first, and the pointer is moved in steps with the button
    held, which is what mouse-driven sortables and sliders listen for.

    This drives the mouse. Native HTML5 drag-and-drop — the dataTransfer kind —
    is a separate protocol that a synthetic mouse does not trigger in Chrome; if
    nothing happens on a page that uses it, that is why.
    """
    tab = await _active_tab()
    import nodriver.cdp.input_ as cdp_input

    try:
        points = []
        for uid in (from_uid, to_uid):
            remote_obj = await _as_element(tab, await _resolve_uid(tab, uid))
            try:
                import nodriver.cdp.dom as cdp_dom
                await tab.send(cdp_dom.scroll_into_view_if_needed(object_id=remote_obj.object_id))
            except Exception:
                pass
            point = await _clickable_point(tab, remote_obj)
            if isinstance(point, str):
                raise ToolFailure(
                    f"Dragging: uid={uid} cannot be reached — {point}. "
                    "Nothing was dragged."
                )
            points.append(point)
        (src_x, src_y), (dst_x, dst_y) = points

        await _move_mouse(tab, src_x, src_y)
        await tab.send(cdp_input.dispatch_mouse_event(
            "mousePressed", x=src_x, y=src_y,
            button=cdp_input.MouseButton.LEFT, buttons=1, click_count=1
        ))
        # Holding the button down across the moves is the part nodriver's
        # mouse_drag left out, and the part every sortable library watches for.
        await _move_mouse(tab, dst_x, dst_y, buttons=1)
        await tab.send(cdp_input.dispatch_mouse_event(
            "mouseReleased", x=dst_x, y=dst_y,
            button=cdp_input.MouseButton.LEFT, buttons=0, click_count=1
        ))
        await tab
        result = f"Dragged uid={from_uid} to uid={to_uid}"
        result += await _maybe_snapshot(include_snapshot)
        return result
    except Exception as e:
        raise ToolFailure(f"Dragging: {e}")


@tool(title="Emulate page conditions", idempotent=True)
async def emulate(
    network_conditions: NetworkConditions = "",
    cpu_throttling_rate: CpuThrottlingRate = 0,
    geolocation: Geolocation = None,
    user_agent: Annotated[
        str | None,
        Field(description=(
            "Override the User-Agent header and navigator.userAgent. Omit to leave "
            "unchanged; pass an empty string to restore Chrome's real one. This does "
            "NOT touch UA client hints (Sec-CH-UA-*), which then contradict the "
            "spoofed UA and give the automation away — use emulate_device for mobile, "
            "it sets both consistently."
        )),
    ] = None,
    color_scheme: ColorScheme = "",
    viewport: Annotated[
        str,
        Field(description=(
            'Viewport override as "WIDTHxHEIGHTxDPR[,mobile][,touch][,landscape]", '
            'e.g. "375x812x3,mobile,touch" or "1920x1080x1". The trailing flags are '
            "optional: `mobile` turns on mobile viewport behaviour, `touch` enables "
            "touch emulation, `landscape` sets the screen orientation. Omitting "
            "`mobile` or `touch` leaves that setting as it is, so resizing after "
            "emulate_device keeps the phone's touch support; turn them off "
            "explicitly with `nomobile` / `notouch`. Empty string leaves the "
            "viewport unchanged."
        )),
    ] = "",
) -> str:
    """Emulate network, CPU, geolocation, user agent, color scheme or viewport.

    Applies to the selected page and persists across navigations until
    reset_emulation. Every parameter is independent — pass only what you want to
    change, leave the rest at their defaults. Settings already in force are
    carried over rather than dropped: a user_agent on its own keeps the client
    hints a device preset established, and a viewport on its own keeps its touch
    and mobile flags unless you clear them with `notouch` / `nomobile`.

    To emulate a real phone or tablet, use emulate_device instead: it sets user
    agent, client hints, viewport, DPR and touch as one coherent set, which
    hand-assembled overrides here get wrong in ways anti-bot systems detect.

    Turning `touch` on in the viewport also changes how `click` behaves — CDP
    mouse input can crash a touch-emulated renderer, so clicks fall back to the
    scripted path (`isTrusted=false`) for as long as touch is enabled.
    """
    tab = await _active_tab()
    results = await _apply_emulation(
        tab,
        network_conditions=network_conditions,
        cpu_throttling_rate=cpu_throttling_rate,
        geolocation=geolocation,
        user_agent=user_agent,
        color_scheme=color_scheme,
        viewport=viewport,
    )

    return "Emulation applied: " + ", ".join(results) if results else "No emulation changes applied."


@tool(title="Reset emulation", idempotent=True)
async def reset_emulation() -> str:
    """Clear every emulation override on the selected page.

    Resets in one call: network throttling, CPU throttling, geolocation, user
    agent and client hints, color scheme, viewport, device pixel ratio, page
    scale and touch emulation — back to the real browser defaults.

    Use after emulate or emulate_device to make the page behave like ordinary
    desktop Chrome again. Turning touch emulation off here also restores trusted
    CDP clicks.
    """
    tab = await _active_tab()
    results = await _reset_emulation(tab)
    return "Emulation reset: " + ", ".join(results)


@tool(title="Emulate device preset", idempotent=True)
async def emulate_device(
    device: DevicePreset,
    color_scheme: ColorScheme = "",
    network_conditions: NetworkConditions = "",
    cpu_throttling_rate: CpuThrottlingRate = 0,
    geolocation: Geolocation = None,
) -> str:
    """Emulate a phone or tablet with one internally consistent set of signals.

    Preferred over assembling `emulate` parameters by hand for mobile work: user
    agent, UA client hints (Sec-CH-UA-*), viewport, device pixel ratio, touch
    support and Accept-Language are set together so they cannot contradict each
    other — a mismatch between them is a classic automation tell.

    Presets are pixel_7, pixel_7_landscape and ipad_air (aliases are listed in
    the `device` parameter). ipad_air deliberately reports desktop-class Safari
    with touch and sends no client hints, which is what a real iPad does.

    Applies to the selected page and survives navigation. To have mobile signals
    present on a page's very first request, pass `device` to new_page or
    navigate_page instead of calling this afterwards. Undo with reset_emulation.
    """
    if _resolve_device_preset(device) is None:
        supported = ", ".join(sorted(_DEVICE_PRESETS))
        raise ToolFailure(f"Unknown device preset '{device}'. Supported presets: {supported}")

    tab = await _active_tab()
    device_results = await _apply_device_preset(tab, device)
    extra_results = await _apply_emulation(
        tab,
        network_conditions=network_conditions,
        cpu_throttling_rate=cpu_throttling_rate,
        geolocation=geolocation,
        color_scheme=color_scheme,
    )
    return "Emulation applied: " + ", ".join([*device_results, *extra_results])


async def _frame_context(tab: Any, frame: str) -> Any:
    """An execution context inside a named frame, for reading its DOM.

    Uses Page.createIsolatedWorld rather than the frame's main world, because
    finding the main world's context id needs Runtime.enable — the one domain this
    server keeps off by default precisely because attaching it is detectable. An
    isolated world shares the DOM, which is what every reader here wants; it does
    not share the page's own JS variables, and the tool descriptions say so.

    Worlds are cached per frame so a loop over rows does not create one per call,
    and a stale one (after the frame navigated) is replaced rather than raised.
    """
    import nodriver.cdp.page as cdp_page

    frame_id, _url = await _resolve_frame(tab, frame)
    key = (getattr(tab, "target_id", None), frame_id)
    context_id = _frame_worlds.get(key)
    if context_id is not None:
        return context_id
    context_id = await tab.send(
        cdp_page.create_isolated_world(
            frame_id=cdp_page.FrameId(frame_id),
            world_name="nodriver-mcp",
            grant_univeral_access=True,
        )
    )
    _frame_worlds[key] = context_id
    return context_id


async def _evaluate_value(
    tab: Any, expression: str, await_promise: bool = False, frame: str = ""
) -> Any:
    """Evaluate an expression and return its value as plain JSON.

    nodriver's Tab.evaluate cannot be used where the result matters. It asks for
    "deep" serialization, so an object comes back as CDP's wire format —
    [["a", {"type": "number", "value": 1}], ...] instead of {"a": 1} — which is
    several times the tokens and not what any caller wants. Worse, on a JS error
    it *returns* the ExceptionDetails object instead of raising, and that object
    is truthy, so `if await tab.evaluate(...)` treats a broken selector as a hit.

    This asks for the value directly and raises on a JS error, so both problems
    disappear at every call site that uses it.
    """
    import nodriver.cdp.runtime as cdp_runtime

    context_id = None
    if frame:
        for attempt in (1, 2):
            try:
                context_id = await _frame_context(tab, frame)
                break
            except Exception:
                # The cached world may belong to a document that has navigated
                # away. Drop it and ask once more before giving up.
                if attempt == 2:
                    raise
                _frame_worlds.clear()

    remote, errors = await tab.send(
        cdp_runtime.evaluate(
            expression=expression,
            user_gesture=True,
            await_promise=await_promise,
            return_by_value=True,
            allow_unsafe_eval_blocked_by_csp=True,
            context_id=context_id,
        )
    )
    if errors:
        text = getattr(errors, "text", None) or "JavaScript error"
        exc = getattr(errors, "exception", None)
        detail = getattr(exc, "description", None) or getattr(exc, "value", None)
        raise RuntimeError(f"{text}: {detail}" if detail else text)
    return remote.value if remote is not None else None


@tool(title="Evaluate JavaScript", open_world=True)
async def evaluate_script(
    function: Annotated[
        str,
        Field(description=(
            'A JavaScript function expression, e.g. "() => document.title" or '
            '"(el) => el.innerText". It is invoked immediately and its return value '
            "is JSON-serialised back to you. Async functions are awaited, so "
            "\"async () => (await fetch('/api/x')).json()\" works. Return a value — "
            "console.log output is not captured. Leave empty when using script_path."
        )),
    ] = "",
    script_path: Annotated[
        str,
        Field(description=(
            "Read the function from this local .js file instead of the `function` "
            "parameter. Use it for anything long or quote-heavy, where escaping the "
            "script into a JSON string is where the mistakes happen."
        )),
    ] = "",
    file_path: Annotated[
        str,
        Field(description=(
            "Write the JSON result to this local path instead of returning it — for "
            "extractions too large to put in the conversation."
        )),
    ] = "",
    frame: Annotated[
        str,
        Field(description=(
            "Run inside one of the page's frames instead of the main document: an "
            "index or frame id from list_frames. Runs in an isolated world, which "
            "shares the frame's DOM but not its own JavaScript variables, so use it "
            "to read and drive the DOM rather than to call the page's own functions. "
            "Ignored when `args` is given, since a uid already carries its frame."
        )),
    ] = "",
    args: Annotated[
        list[str] | None,
        Field(description=(
            "Element uids from find_elements or take_snapshot, resolved to live DOM "
            "nodes and passed as the function's arguments. The first uid is also "
            "bound as `this`. Omit for page-level scripts."
        )),
    ] = None,
) -> str:
    """Run JavaScript inside the page and get the result back as JSON.

    The escape hatch for anything the other tools do not cover: reading computed
    styles, calling a page's own JS API, or extracting structured data in a
    single round trip instead of a dozen snapshot-and-click cycles.

    Without `args` the function runs at page level in the main world. With
    `args`, the given uids become real element references, which is how you
    operate on one specific element from a snapshot.

    Return values must be JSON-serialisable — DOM nodes, functions and circular
    structures are not, so map them to plain values inside the function. A script
    that throws comes back as a failed call carrying the JavaScript error, not as
    a result you have to inspect for the word "Error".

    Pass script_path to run a function kept in a .js file, and file_path to write
    the result to disk instead of into the conversation.
    """
    if script_path:
        if function.strip():
            raise ToolFailure("Pass either function or script_path, not both.")
        try:
            with open(script_path, encoding="utf-8") as fh:
                function = fh.read()
        except OSError as e:
            raise ToolFailure(f"Reading {script_path}: {e}")
    if not function.strip():
        raise ToolFailure("Nothing to run — provide function or script_path.")

    def _deliver(value: Any) -> str:
        # CDP serialises a DOM node by value as {} — a successful-looking empty
        # object. An agent reads that as "the element has no properties" or "the
        # page is broken" and debugs the wrong thing, so the page is asked what
        # the value was before it got flattened.
        if isinstance(value, dict) and _UNSERIALISABLE_KEY in value:
            what = value[_UNSERIALISABLE_KEY]
            raise ToolFailure(
                f"The function returned {what}, which cannot be sent as JSON — "
                "it would arrive as an empty object. Return plain values instead, "
                "e.g. el.textContent, el.getAttribute('href'), or el.outerHTML. "
                "To act on an element, use its uid from take_snapshot with click "
                "or fill, or pass uids via the args parameter."
            )
        payload = json.dumps(value, default=str)
        if file_path:
            try:
                with open(file_path, "w", encoding="utf-8") as fh:
                    fh.write(payload)
            except OSError as e:
                raise ToolFailure(f"Writing {file_path}: {e}")
            return f"Result ({len(payload)} chars) written to {file_path}."
        return f"```json\n{payload}\n```"

    tab = await _active_tab()
    try:
        if args:
            # Resolve uids to remote objects and call the function with them.
            import nodriver.cdp.runtime as cdp_runtime

            remote_objs = []
            arg_objects = []
            for uid in args:
                remote_obj = await _resolve_uid(tab, uid)
                remote_objs.append(remote_obj)
                arg_objects.append(cdp_runtime.CallArgument(object_id=remote_obj.object_id))

            # call_function_on requires a binding target for its execution
            # context; use the first resolved element (also bound as `this`).
            remote = await _call_function_on(
                tab,
                function_declaration=(
                    "async function(...__a) { const __v = await "
                    f"({function}).apply(this, __a);{_UNSERIALISABLE_CHECK_JS} }}"
                ),
                object_id=remote_objs[0].object_id,
                arguments=arg_objects,
                return_by_value=True,
            )
            value = remote.value if remote else None
            return _deliver(value)
        else:
            # Simple evaluation without element args
            # If user passed a function declaration, wrap it in a call
            expr = function.strip()
            if expr.startswith("(") or expr.startswith("function") or expr.startswith("async"):
                expr = f"({expr})()"
            expr = _wrap_unserialisable_check(expr)
            result = await _evaluate_value(tab, expr, await_promise=True, frame=frame)
            return _deliver(result)
    except Exception as e:
        raise ToolFailure(f"{e}")


@tool(title="Fill input", open_world=True)
async def fill(
    uid: Uid,
    value: Annotated[
        str,
        Field(description=(
            "The text to enter. For a <select> element this must match the option's "
            "value attribute, not its visible label."
        )),
    ],
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Set the value of an input, textarea, select or contenteditable element.

    Selects whatever is already in the field and types over it, character by
    character, so `input` events fire and React/Vue-style controlled components
    register the change. It deliberately does not blank the field first: that
    makes such components re-render, the focus follows the replaced node, and
    the keystrokes end up nowhere. For <select>, the option is chosen by value
    and a `change` event is dispatched.

    The value is read back afterwards. If it did not land you get an error, not
    a success you cannot trust — a field can be read-only, disabled, covered by
    an overlay, or rewrite what you type, and silently reporting success would
    send you looking for the problem several steps later.

    Use type_text instead when you want to append to a focused field rather than
    replace its contents. For several fields at once, fill_form does it in one
    round trip.
    """
    tab = await _active_tab()
    try:
        note = await _fill_element(tab, uid, value)
        result = f"Filled uid={uid} with \"{value}\"{note}"
        result += await _maybe_snapshot(include_snapshot)
        return result
    except Exception as e:
        raise ToolFailure(f"Filling uid={uid}: {e}")


class FormField(BaseModel):
    """A single field for fill_form to populate."""

    uid: Annotated[
        str,
        Field(description="Element uid from find_elements or take_snapshot, e.g. \"4_12\"."),
    ]
    value: Annotated[
        str,
        Field(description=(
            "The text to enter. For a <select> element, the option's value "
            "attribute rather than its visible label."
        )),
    ]


@tool(title="Fill form", open_world=True)
async def fill_form(
    elements: Annotated[
        list[FormField],
        Field(description=(
            'The fields to fill, in order — each entry is {"uid": "...", "value": "..."}.'
        )),
    ],
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Fill several form fields in a single call.

    Behaves like `fill` per field, but costs one round trip instead of one per
    field. Fields are processed in the order given, which matters on pages that
    reveal or enable later fields in response to earlier ones.

    A field that fails does not abort the rest: the response reports success or
    the specific error per uid, so a partially filled form is always visible
    rather than silent.
    """
    tab = await _active_tab()
    results = []
    for elem_spec in elements:
        uid = elem_spec.uid
        value = elem_spec.value
        try:
            note = await _fill_element(tab, uid, value)
            results.append(f"  uid={uid}: filled{note}")
        except Exception as e:
            results.append(f"  uid={uid}: error — {e}")
            # A failed field leaves focus and the editing selection wherever it
            # stopped, and the next field's keystrokes would land there. Blur so
            # each entry starts from a known state.
            try:
                await _evaluate_value(
                    tab, "(document.activeElement && document.activeElement.blur(), true)"
                )
            except Exception:
                pass
    result = "Form fill results:\n" + "\n".join(results)
    result += await _maybe_snapshot(include_snapshot)
    return result


@tool(title="Check or uncheck a box", open_world=True)
async def set_checked(
    uid: Uid,
    checked: Annotated[
        bool,
        Field(description=(
            "True to tick the box or select the radio, False to untick it. Radio "
            "buttons cannot be unticked by the browser — select a different one "
            "in the group instead."
        )),
    ] = True,
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Tick or untick a checkbox, or select a radio button, and verify it took.

    Use this instead of fill for anything with a checked state. fill types over a
    field's text, which a checkbox does not have — and its read-back compares
    `value`, which a checkbox never changes, so a fill could report success while
    nothing was selected.

    Idempotent: asking for the state it is already in is reported and does not
    click. Otherwise it delivers a real CDP click, on the element or, when the
    input is visually hidden behind a styled label (the usual custom-control
    pattern), on the label that controls it. The state is read back afterwards, so
    a failure is an error rather than a success you cannot trust.
    """
    tab = await _active_tab()
    try:
        remote_obj = await _resolve_uid(tab, uid)
        probe = await _call_function_on(
            tab,
            function_declaration=_PROBE_FIELD,
            object_id=remote_obj.object_id,
            return_by_value=True,
        )
        info = probe.value if probe and isinstance(probe.value, dict) else None
        if not info or info.get("type") not in ("checkbox", "radio"):
            found = (info or {}).get("type") or (info or {}).get("tag") or "unknown"
            raise ToolFailure(
                f"uid={uid} is not a checkbox or radio (it is {found}). "
                "Use fill for text fields, select_option for a <select>, or click "
                "for anything else."
            )
        if info.get("disabled"):
            raise ToolFailure(f"Uid={uid} is disabled, so its state cannot be changed.")

        field_type = str(info["type"])
        before = await _read_field(tab, remote_obj, field_type) == "true"
        if before == checked:
            return (
                f"uid={uid} is already {'checked' if checked else 'unchecked'}; "
                "nothing to do."
            ) + await _maybe_snapshot(include_snapshot)
        if field_type == "radio" and not checked:
            raise ToolFailure(
                f"a radio button cannot be unchecked directly. Call "
                f"set_checked on another radio in the same group instead."
            )

        # A custom-styled control hides the real input and shows a label, so the
        # input has no clickable point of its own — the label is what a person
        # clicks, and clicking it toggles the input.
        target = remote_obj
        note = ""
        point = await _clickable_point(tab, remote_obj)
        if isinstance(point, str):
            label = await _call_function_on(
                tab,
                function_declaration=(
                    "function() { if (this.id) { const l = document.querySelector("
                    "'label[for=' + CSS.escape(this.id) + ']'); if (l) return l; } "
                    "return this.closest('label'); }"
                ),
                object_id=remote_obj.object_id,
            )
            if label is not None and getattr(label, "object_id", None):
                label_point = await _clickable_point(tab, label)
                if not isinstance(label_point, str):
                    target, point, note = label, label_point, " (clicked its label)"
        if isinstance(point, str):
            raise ToolFailure(
                f"cannot click uid={uid}: {point}. Dismiss whatever is in "
                "the way, or scroll it into view, and try again."
            )

        await _cdp_click(tab, target, point[0], point[1], False)
        after = await _read_field(tab, remote_obj, field_type) == "true"
        if after != checked:
            raise ToolFailure(
                f"uid={uid} is still {'unchecked' if checked else 'checked'} "
                "after the click. Something may be intercepting it, or the page "
                "resets the control."
            )
        state = "checked" if checked else "unchecked"
        return f"uid={uid} is now {state}{note}." + await _maybe_snapshot(include_snapshot)
    except Exception as e:
        raise ToolFailure(f"Setting uid={uid}: {e}")


@tool(title="Choose a select option", open_world=True)
async def select_option(
    uid: Uid,
    option: Annotated[
        str,
        Field(description=(
            "The option to choose. Matched against the value attribute first, then "
            "the visible label, then — if it is a plain number — the position in "
            "the list. A failure names every option the <select> actually has."
        )),
    ],
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Choose an option in a <select>, by value, visible label or index.

    fill also works on a <select>, but only matches the value attribute, which is
    not what a snapshot shows you — so it had to be guessed. This matches what you
    can actually see, and when nothing matches it lists the real options instead of
    only saying no.
    """
    tab = await _active_tab()
    try:
        remote_obj = await _resolve_uid(tab, uid)
        probe = await _call_function_on(
            tab,
            function_declaration=_PROBE_FIELD,
            object_id=remote_obj.object_id,
            return_by_value=True,
        )
        info = probe.value if probe and isinstance(probe.value, dict) else None
        if not info or info.get("tag") != "select":
            found = (info or {}).get("tag") or "unknown"
            raise ToolFailure(
                f"uid={uid} is not a <select> (it is <{found}>). Use "
                "set_checked for checkboxes and radios, or fill for text fields."
            )
        if info.get("disabled"):
            raise ToolFailure(f"Uid={uid} is disabled, so no option can be chosen.")

        note = await _set_select_value(tab, remote_obj, option)
        chosen = await _read_field(tab, remote_obj)
        return (
            f"uid={uid} is now set to {chosen!r}{note}."
            + await _maybe_snapshot(include_snapshot)
        )
    except Exception as e:
        raise ToolFailure(f"Selecting in uid={uid}: {e}")


@tool(title="Get console message", read_only=True)
async def get_console_message(
    msgid: Annotated[
        int,
        Field(ge=0, description="Message id, as shown in square brackets by list_console_messages."),
    ],
) -> str:
    """Read one console message in full, by id.

    list_console_messages truncates every entry to 200 characters; use this to
    get a complete stack trace or error payload.

    Requires enable_console_collection to have been called for this page. The
    server leaves the CDP Runtime domain disabled by default because enabling it
    is itself something sites can detect.
    """
    tab = await _active_tab()
    if id(tab) not in _console_collection_enabled_tabs and not _any_console_messages():
        raise ToolFailure("Console collection is disabled for the current page. Call enable_console_collection first.")
    match = [m for m in _all_console_messages() if m.get("seq") == msgid]
    if not match:
        raise ToolFailure(f"No console message with id {msgid}.")
    msg = match[-1]
    return f"[{msg['type']}] {msg['text']} (timestamp: {msg['timestamp']})"


@tool(title="Get cookies", read_only=True)
async def get_cookies(
    url: Annotated[
        str,
        Field(description=(
            "Only return cookies that would be sent to this URL (matching domain, path "
            "and secure flag). Empty string returns every cookie in the browser."
        )),
    ] = "",
) -> str:
    """List browser cookies with their domain, path and secure flag.

    Reads the whole browser cookie jar, not just the current page, unless you
    pass `url`. Values are returned in full, so treat the output as sensitive —
    it contains live session tokens.

    To carry these across a browser restart use save_session, or switch to a
    persistent profile with use_profile.
    """
    tab = await _active_tab()
    import nodriver.cdp.network as cdp_net
    import nodriver.cdp.storage as cdp_storage
    if url:
        cookies = await tab.send(cdp_net.get_cookies(urls=[url]))
    else:
        # Network.getCookies returns only the cookies of the tab it is sent to,
        # despite the name — with two tabs open it silently answers about
        # whichever one happens to be selected. Storage.getCookies is the
        # whole-jar call this tool documents.
        cookies = await tab.send(cdp_storage.get_cookies())
    lines = [f"Cookies ({len(cookies)}):"]
    for c in cookies:
        # Expiry, httpOnly and sameSite decide whether a cookie survives a
        # restart and whether the page's own JS can even see it — the questions
        # this tool exists to answer. Without them a session cookie and a
        # year-long one printed identically.
        attrs = [f"domain={c.domain}", f"path={c.path}"]
        expires = getattr(c, "expires", None)
        if not expires or expires < 0:
            attrs.append("expires=session (lost when the browser closes)")
        else:
            try:
                attrs.append(
                    "expires="
                    + datetime.fromtimestamp(expires, tz=timezone.utc)
                    .strftime("%Y-%m-%d %H:%M UTC")
                )
            except (OverflowError, OSError, ValueError):
                attrs.append(f"expires={expires}")
        if c.secure:
            attrs.append("secure")
        if getattr(c, "http_only", False):
            attrs.append("httpOnly")
        same_site = getattr(c, "same_site", None)
        if same_site is not None:
            attrs.append(f"sameSite={getattr(same_site, 'value', same_site)}")
        lines.append(f"  {c.name}={c.value} ({', '.join(attrs)})")
    return "\n".join(lines)


@tool(title="Get localStorage", read_only=True)
async def get_local_storage() -> str:
    """Read all localStorage entries for the current page's origin.

    Values are truncated to 200 characters each; for one entry in full use
    evaluate_script with `() => localStorage.getItem("key")`.

    localStorage is scoped per origin, so this returns nothing on about:blank —
    navigate to the site first. sessionStorage is not included.
    """
    tab = await _active_tab()
    data = await tab.get_local_storage()
    lines = ["localStorage items:"]
    for k, v in (data or {}).items():
        lines.append(f"  {k}: {str(v)[:200]}")
    return "\n".join(lines)


@tool(title="Get network request", read_only=True)
async def get_network_request(
    reqid: Annotated[
        int | None,
        Field(description=(
            "Request id, as shown in square brackets by list_network_requests. "
            "Omit to get the most recent request."
        )),
    ] = None,
    request_file_path: Annotated[
        str,
        Field(description=(
            "Write the request body (POST data) to this local file path instead of "
            "including it in the response."
        )),
    ] = "",
    response_file_path: Annotated[
        str,
        Field(description=(
            "Write the response body to this local file path instead of including it. "
            "Use this for binary responses (images, PDFs, archives) — they are "
            "base64-decoded on the way out."
        )),
    ] = "",
) -> str:
    """Inspect one network request: URL, method, resource type and both bodies.

    Often the fastest way to get structured data out of a site: find the page's
    own API call with list_network_requests, then read the JSON it already
    received here, instead of scraping the rendered DOM.

    Inline bodies are truncated at 5000 characters, so pass a file path for
    anything larger. Response bodies are only available while Chrome still holds
    them in its buffer — for a long-finished request the entry may still be
    listed while its body is already gone.
    """
    import nodriver.cdp.network as cdp_net

    tab = await _active_tab()
    if reqid is None:
        if not _network_requests:
            return "No network requests collected."
        req = _network_requests[-1]
    else:
        match = [r for r in _all_network_requests() if r.get("seq") == reqid]
        if not match:
            raise ToolFailure(f"No network request with id {reqid}.")
        req = match[-1]

    lines = [f"Request #{reqid if reqid is not None else 'latest'}:"]
    lines.append(f"  URL: {req['url']}")
    lines.append(f"  Method: {req['method']}")
    lines.append(f"  Type: {req['type']}")

    status = req.get("status")
    if status is None and req.get("failed"):
        lines.append(f"  Outcome: FAILED — {req.get('status_text') or 'network error'}")
    elif status is None:
        lines.append("  Outcome: still in flight (no response yet)")
    else:
        text = f" {req['status_text']}" if req.get("status_text") else ""
        lines.append(f"  Status: {status}{text}")
        if req.get("failed"):
            lines.append(
                "  Note: the response arrived but its body did not finish loading"
                " — normal for a fetch() whose body is never read."
            )
    if req.get("redirect_to"):
        lines.append(f"  Redirected to: {req['redirect_to']}")
    if req.get("mime_type"):
        lines.append(f"  Content type: {req['mime_type']}")
    detail = _request_timing(req).strip()
    if detail:
        lines.append(f"  Transfer: {detail}")
    phases = _format_timing(req)
    if phases:
        lines.append(f"  Timing: {phases}")
    initiator = _format_initiator(req)
    if initiator:
        lines.append(f"  Initiator: {initiator}")
    headers = req.get("response_headers") or {}
    if headers:
        lines.append(f"  Response headers ({len(headers)}):")
        for key in sorted(headers):
            lines.append(f"    {key}: {headers[key][:200]}")

    if req.get("redirect_to"):
        # Chrome reuses the same CDP request ID down the chain. Live body
        # lookups would return later data under this earlier hop's URL.
        post = req.get("post_data")
        if request_file_path:
            if post is None or req.get("post_data_truncated"):
                lines.append("  Request file not written: no complete request body recorded for this redirect hop.")
            else:
                try:
                    with open(request_file_path, "w", encoding="utf-8") as f:
                        f.write(post)
                    lines.append(f"  Request body saved to: {request_file_path}")
                except OSError as e:
                    lines.append(f"  Request file could not be written: {e}")
        elif post is not None:
            suffix = " …(truncated)" if len(post) > 5000 or req.get("post_data_truncated") else ""
            lines.append(f"  Request body recorded for this hop: {post[:5000]}{suffix}")
        lines.append("  Response body unavailable for this redirect hop.")
        if response_file_path:
            lines.append("  Response file not written.")
        return "\n".join(lines)

    if req.get("type") == "WebSocket":
        frames = req.get("frames") or []
        if req.get("frames_dropped"):
            lines.append(
                f"  Frames: showing the last {len(frames)}; "
                f"{req['frames_dropped']} older one(s) dropped."
            )
        else:
            lines.append(f"  Frames ({len(frames)}):")
        for frame in frames:
            arrow = "->" if frame["dir"] == "sent" else "<-"
            suffix = " …(truncated)" if frame.get("truncated") else ""
            kind = "" if frame["kind"] == "text" else f" [{frame['kind']}]"
            lines.append(f"    {arrow}{kind} {frame['data']}{suffix}")
        # There is no response body for a socket, so stop before asking for one.
        return "\n".join(lines)

    if req.get("messages_total"):
        messages = req.get("messages") or []
        dropped = req["messages_total"] - len(messages)
        lines.append(
            f"  Server-sent events ({req['messages_total']}"
            + (f"; showing the last {len(messages)}" if dropped else "") + "):"
        )
        for m in messages:
            label = "" if m["event"] == "message" else f"[{m['event']}] "
            suffix = " …(truncated)" if m.get("truncated") else ""
            lines.append(f"    <- {label}{m['data']}{suffix}")

    # CDP request IDs belong to a target; the public reqid belongs to the whole
    # worker. Switching tabs must never pair one tab's metadata with another's body.
    target = req.get("target")
    if target and target != _target_key(tab):
        browser = await _get_browser()
        tab = next((candidate for candidate in browser.tabs if _target_key(candidate) == target), None)
    if tab is not None:
        await _auto_enable_network_collection(tab)

    try:
        if tab is None:
            raise RuntimeError("The tab that made this request is closed.")
        request_body = await tab.send(cdp_net.get_request_post_data(cdp_net.RequestId(req["id"])))
        if request_file_path:
            with open(request_file_path, "w", encoding="utf-8") as f:
                f.write(request_body)
            lines.append(f"  Request body saved to: {request_file_path}")
        elif request_body:
            lines.append(f"  Request body ({len(request_body)} chars): {request_body[:5000]}")
    except Exception as e:
        if request_file_path:
            lines.append(f"  Request body: Error — {e}")

    try:
        if tab is None:
            raise RuntimeError("The tab that made this request is closed.")
        body_result = await tab.send(cdp_net.get_response_body(cdp_net.RequestId(req['id'])))
        body_content = body_result[0]
        is_base64 = body_result[1]

        if response_file_path:
            if is_base64:
                with open(response_file_path, "wb") as f:
                    f.write(base64.b64decode(body_content))
            else:
                with open(response_file_path, "w") as f:
                    f.write(body_content)
            lines.append(f"  Response body saved to: {response_file_path}")
        else:
            lines.append(f"  Response body ({len(body_content)} chars): {body_content[:5000]}")
    except Exception as e:
        captured = req.get("captured_file")
        if captured and os.path.isfile(captured):
            # Chrome no longer has it, but capture_bodies took it on the way in.
            if response_file_path:
                shutil.copyfile(captured, response_file_path)
                lines.append(f"  Response body saved to: {response_file_path} (from the capture)")
            else:
                with open(captured, "rb") as f:
                    raw = f.read()
                text = raw.decode("utf-8", errors="replace")
                lines.append(
                    f"  Response body ({len(raw)} bytes, from the capture at {captured}): {text[:5000]}"
                )
        else:
            lines.append(f"  Response body: Error — {e}")
            if captured:
                lines.append(f"  Captured copy {captured} no longer exists.")
        return "\n".join(lines)
    if req.get("captured_file"):
        lines.append(f"  Also captured to: {req['captured_file']}")

    return "\n".join(lines)


@tool(title="Handle JavaScript dialog")
async def handle_dialog(
    action: Annotated[
        Literal["accept", "dismiss"],
        Field(description=(
            'Accept (OK) or dismiss (Cancel) the dialog. Either closes an alert(); '
            "for confirm() the choice is what the page's JavaScript receives."
        )),
    ] = "accept",
    prompt_text: Annotated[
        str,
        Field(description=(
            "Text to enter into a prompt() dialog before accepting it. Ignored for "
            "alert() and confirm() dialogs."
        )),
    ] = "",
) -> str:
    """Answer an open JavaScript dialog — alert, confirm or prompt.

    A dialog blocks the page and every subsequent tool call until it is handled,
    so call this as soon as one appears. Returns an error if no dialog is open.

    beforeunload dialogs triggered by navigating away are handled automatically
    via navigate_page's `handle_before_unload` parameter; this tool is for
    dialogs the page opens by itself.
    """
    tab = await _active_tab()
    import nodriver.cdp.page as cdp_page

    # A dialog blocks the renderer, so this must not be the call that discovers
    # the Page domain was never enabled: Chrome reports a dialog only to a client
    # that enabled it, and without that this answered "no dialog is showing"
    # while being wedged by one.
    await _auto_enable_dialog_tracking(tab)
    pending = _open_dialogs.get(_target_key(tab))
    try:
        if action == "accept":
            await tab.send(cdp_page.handle_java_script_dialog(accept=True, prompt_text=prompt_text))
        else:
            await tab.send(cdp_page.handle_java_script_dialog(accept=False))
    except Exception as e:
        if pending is None:
            raise ToolFailure(
                "No dialog is open on this page. If one opened before the "
                "first navigation on this tab, it was not being tracked; the page "
                f"may still be blocked by it. ({e})"
            )
        raise ToolFailure(f"Handling dialog (is one open?): {e}")
    _open_dialogs.pop(_target_key(tab), None)
    if pending:
        detail = f' ({pending["type"]}: "{pending["message"][:120]}")' if pending.get("message") else ""
        return f"Dialog {action}ed{detail}."
    return f"Dialog {action}ed."


@tool(title="Hover element", open_world=True)
async def hover(uid: Uid, include_snapshot: IncludeSnapshot = False) -> str:
    """Move the mouse over an element without clicking it.

    This is how you open hover-triggered menus, tooltips and dropdowns before
    reading what they reveal — pass include_snapshot=true to get the revealed
    content back in the same call.

    The element is scrolled into view and hit-tested first, the same way click
    does it: a point that lands on a sticky header instead opens that header's
    menu, not the one you asked for. If something covers the element, this says
    what, rather than hovering the wrong thing.
    """
    tab = await _active_tab()
    try:
        remote_obj = await _as_element(tab, await _resolve_uid(tab, uid))
        try:
            import nodriver.cdp.dom as cdp_dom
            await tab.send(cdp_dom.scroll_into_view_if_needed(object_id=remote_obj.object_id))
        except Exception:
            pass
        point = await _clickable_point(tab, remote_obj)
        if isinstance(point, str):
            raise ToolFailure(
                f"hovering uid={uid}: {point}, so the pointer would land on "
                "that instead. Dismiss or scroll past whatever is in the way."
            )
        await _move_mouse(tab, point[0], point[1])
        result = f"Hovered over uid={uid}"
        result += await _maybe_snapshot(include_snapshot)
        return result
    except Exception as e:
        raise ToolFailure(f"Hovering uid={uid}: {e}")


@tool(title="List console messages", read_only=True)
async def list_console_messages(
    page_size: Annotated[
        int | None,
        Field(ge=1, description="Maximum number of messages to return. Omit to return all."),
    ] = None,
    page_idx: Annotated[
        int, Field(ge=0, description="0-based page number, used together with page_size.")
    ] = 0,
    types: Annotated[
        list[
            Literal[
                "log", "debug", "info", "error", "warning", "dir", "dirxml", "table",
                "trace", "clear", "startGroup", "startGroupCollapsed", "endGroup",
                "assert", "profile", "profileEnd", "count", "timeEnd",
            ]
        ]
        | None,
        Field(description=(
            'Only return these console types, e.g. ["error", "warning"]. Note the '
            'value is "warning", not "warn". Omit for all types.'
        )),
    ] = None,
    include_preserved_messages: Annotated[
        bool,
        Field(description=(
            "Also include messages from before the last navigation — the server keeps "
            "the previous 3 navigations. Default false: current page only."
        )),
    ] = False,
) -> str:
    """List console output collected for the selected page.

    Requires enable_console_collection first. Console capture is opt-in because
    it needs the CDP Runtime domain, which some sites use to detect an attached
    debugger; without it this returns a reminder instead of messages.

    Each line is prefixed with its id and truncated to 200 characters — pass the
    id to get_console_message for the full text. Only the most recent 1000
    messages are retained.
    """
    tab = await _active_tab()
    # Disabling collection is advertised as leaving what was already captured
    # readable — that is the whole point of turning it off before an anti-bot
    # check. Only refuse when the buffer is genuinely empty, which is the case
    # where "enable it first" is actually the right advice.
    if id(tab) not in _console_collection_enabled_tabs and not _any_console_messages():
        return "Console collection is disabled for the current page. Call enable_console_collection first."

    if include_preserved_messages:
        all_msgs = []
        for batch in _preserved_console_messages:
            all_msgs.extend(batch)
        all_msgs.extend(_console_messages)
        filtered = all_msgs
    else:
        filtered = list(_console_messages)

    if types:
        filtered = [m for m in filtered if m["type"] in types]

    total = len(filtered)
    if page_size:
        start = page_idx * page_size
        filtered = filtered[start:start + page_size]

    lines = [f"Console messages ({len(filtered)} of {total}):"]
    for msg in filtered:
        lines.append(f"  [{msg.get('seq', '?')}] [{msg['type']}] {msg['text'][:200]}")
    return "\n".join(lines)


@tool(title="Enable console collection", idempotent=True)
async def enable_console_collection() -> str:
    """Start capturing console output on the current page.

    Call this before list_console_messages or get_console_message — neither
    returns anything until collection is on. Network capture, by contrast, is
    always on and needs no equivalent call.

    This is opt-in rather than automatic because it enables the CDP Runtime
    domain, which some anti-bot scripts probe for to detect an attached
    debugger. Leave it off while stealth matters, and use
    disable_console_collection when you are done debugging.

    Applies per page: a new tab needs its own call.
    """
    tab = await _active_tab()
    changed = await _enable_console_collection(tab)
    if changed:
        return "Console collection enabled on the current page."
    return "Console collection was already enabled on the current page."


@tool(title="Disable console collection", idempotent=True)
async def disable_console_collection() -> str:
    """Stop capturing console output on the current page.

    Turns the CDP Runtime domain back off, which restores the quieter,
    harder-to-detect default — worth doing once you are finished debugging and
    the page still has anti-bot checks ahead of it.

    Messages already collected stay readable; only new ones stop arriving.
    """
    tab = await _active_tab()
    changed = await _disable_console_collection(tab)
    if changed:
        return "Console collection disabled on the current page."
    return "Console collection was already disabled on the current page."


@tool(title="Mark network activity", read_only=True)
async def mark_network() -> str:
    """Return a token for the selected tab. Call before a UI action, then pass the
    token as list_network_requests(since=...) to see requests observed afterwards.
    Background traffic in this tab is included. The newest 64 markers are kept.
    """
    tab = await _active_tab()
    target = _target_key(tab)
    if not tab.session_id and target:
        await tab.attach()
    await _auto_enable_network_collection(tab)
    session_key = (tab.target_id, tab.session_id)
    if not target or session_key not in _network_collection_enabled_tabs or id(tab) not in _network_handler_targets:
        raise ToolFailure(
            "Network collection is unavailable on the selected tab. Select an open page and retry."
        )

    if len(_network_markers) >= _NETWORK_MARKER_LIMIT:
        old_target, _, _ = _network_markers.pop(next(iter(_network_markers)))
        if not any(marker[0] == old_target for marker in _network_markers.values()):
            _marked_tab_counts.pop(old_target, None)
    token = secrets.token_hex(8)
    _network_markers[token] = (target, _request_counter, _marked_tab_counts.setdefault(target, 0))
    return token


def _compact_request_path(url: str, page_url: str) -> str:
    from urllib.parse import urlsplit

    try:
        address = urlsplit(url)
        if address.scheme not in {"http", "https", "ws", "wss"}:
            return (address.scheme or "unknown") + ":"
        host = address.netloc.rsplit("@", 1)[-1]
        page_host = urlsplit(page_url).netloc.rsplit("@", 1)[-1]
        path = address.path or "/"
        if host != page_host:
            path = f"//{host}{path}"
        return path if len(path) <= 150 else path[:149] + "…"
    except ValueError:
        return "(unparsed URL)"


@tool(title="List network requests", read_only=True)
async def list_network_requests(
    page_size: Annotated[
        int | None,
        Field(ge=1, description="Requests per page. Defaults to 20 with a marker, otherwise all."),
    ] = None,
    page_idx: Annotated[
        int, Field(ge=0, description="0-based page number, used together with page_size.")
    ] = 0,
    resource_types: Annotated[
        list[ResourceTypeName] | None,
        Field(description=(
            'Only return these resource types. ["XHR", "Fetch"] is the useful filter '
            "for finding a page's own API calls. Matching is case-insensitive. Omit "
            "for all types."
        )),
    ] = None,
    url_filter: Annotated[
        str,
        Field(description=(
            "Only return requests whose URL contains this substring (plain text, not "
            'a regex), e.g. "/api/" or "graphql".'
        )),
    ] = "",
    include_preserved_requests: Annotated[
        bool,
        Field(description=(
            "Also include requests from before the last navigation — the server keeps "
            "the previous 3 navigations. Default false: current page only."
        )),
    ] = False,
    since: Annotated[
        str | None,
        Field(description="Token from mark_network. Return compact rows for this tab, across navigations."),
    ] = None,
) -> str:
    """List the network requests the selected page has made.

    Collection is automatic — unlike console capture, nothing needs enabling.

    The main use is finding the JSON API a page calls: filter with
    resource_types=["XHR", "Fetch"], then pass the id from the square brackets
    to get_network_request to read the actual response body. That is usually far
    cheaper and more reliable than scraping the rendered DOM.

    Each navigation retains up to 1000 requests. With a marker, rows omit URL
    credentials, queries and fragments. Use get_network_request for full details.
    """
    lost = 0
    if since is not None:
        tab = await _active_tab()
        marker = _network_markers.get(since)
        if marker is None:
            raise ToolFailure("Unknown or expired network marker. Call mark_network before the next action.")
        target, first_seq, start_count = marker
        if target != _target_key(tab):
            raise ToolFailure("This network marker belongs to a different tab. Select the original tab.")
        filtered = [
            r for r in _all_network_requests() if r.get("target") == target and r["seq"] >= first_seq
        ]
        lost = _marked_tab_counts[target] - start_count - len(filtered)
        page_size = page_size or 20
    elif include_preserved_requests:
        filtered = _all_network_requests()
    else:
        filtered = list(_network_requests)

    if resource_types:
        filtered = [r for r in filtered if r["type"].lower() in [t.lower() for t in resource_types]]
    if url_filter:
        filtered = [r for r in filtered if url_filter in r["url"]]

    total = len(filtered)
    if page_size:
        start = page_idx * page_size
        filtered = filtered[start:start + page_size]

    lines = [f"Network requests ({len(filtered)} of {total}):"]
    if since is not None:
        for req in filtered:
            path = _compact_request_path(req["url"], tab.target.url or "")
            lines.append(f"  [{req['seq']}] {_request_outcome(req)} {req['method']} {path}")
        if (page_idx + 1) * page_size < total:
            lines.append(f"More: page_idx={page_idx + 1}")
        if lost:
            lines.append(f"Incomplete: {lost} request(s) from this tab expired from history before filtering.")
        return "\n".join(lines)
    for req in filtered:
        lines.append(
            f"  [{req.get('seq', '?')}] {_request_outcome(req)} {req['method']} "
            f"{req['url'][:150]} ({req['type']}){_request_timing(req)}"
        )
    return "\n".join(lines)


@tool(title="List open pages", read_only=True)
async def list_pages() -> str:
    """List every open browser tab with its index, URL and title.

    The index shown here is the `page_id` taken by select_page and close_page.
    Indices are positional and shift whenever a tab opens or closes, so re-read
    them here rather than reusing an index from an earlier call.

    Tools act on the page chosen with select_page, or on the most recently
    opened tab if none was selected; the selected one is marked here.

    Each entry also carries the page's CDP targetId, which is the stable
    identity of a tab: unlike the index it survives other tabs opening and
    closing, and it is what CDP-level tooling and logs refer to.
    """
    browser = await _get_browser()
    await _refresh_targets(browser)
    active = await _active_tab()
    lines = ["Open pages:"]
    for i, tab in enumerate(browser.tabs):
        url = tab.target.url or "about:blank"
        title = tab.target.title or ""
        target_id = str(tab.target.target_id) if tab.target else "?"
        mark = "  <- selected" if tab is active else ""
        lines.append(f"  [{i}] {url} — {title} (targetId={target_id}){mark}")
    return "\n".join(lines)


@tool(title="Navigate page", open_world=True)
async def navigate_page(
    type: Annotated[
        Literal["url", "back", "forward", "reload"],
        Field(description=(
            'The kind of navigation: "url" loads `url`, "back" and "forward" move '
            'through session history, "reload" reloads the current page.'
        )),
    ] = "url",
    url: Annotated[
        str,
        Field(description=(
            'Target URL — required when type="url", ignored otherwise. Include the '
            'scheme: "https://example.com", not "example.com".'
        )),
    ] = "",
    ignore_cache: Annotated[
        bool,
        Field(description='Bypass the HTTP cache (a hard reload). Only applies to type="reload".'),
    ] = False,
    handle_before_unload: Annotated[
        Literal["accept", "dismiss"],
        Field(description=(
            'How to answer a beforeunload confirmation ("Leave site?") raised by the '
            'page being left. "accept" leaves, "dismiss" stays — in which case the '
            "navigation does not happen."
        )),
    ] = "accept",
    init_script: Annotated[
        str,
        Field(description=(
            "JavaScript executed in every new document before any of the page's own "
            "scripts, for this navigation. Use it to stub out APIs or plant values a "
            "page reads at startup. Plain statements, not a function expression."
        )),
    ] = "",
    timeout: TimeoutMs = 0,
    device: DevicePreset = "",
) -> str:
    """Navigate the selected page — load a URL, or go back, forward or reload.

    Navigating rotates the collected logs: the previous page's console and
    network entries move into the preserved history (the last 3 navigations are
    kept), still reachable via `include_preserved_*` on the list tools.

    Passing `device` applies the emulation before the request is sent, so the
    server sees mobile signals on the very first byte — calling emulate_device
    afterwards is too late for that first request.

    Returns the resulting URL together with all open pages. This reuses the
    current tab; use new_page to open an additional one.
    """
    tab = await _active_tab()

    if device and _resolve_device_preset(device) is None:
        supported = ", ".join(sorted(_DEVICE_PRESETS))
        raise ToolFailure(f"Unknown device preset '{device}'. Supported presets: {supported}")
    if type == "url" and not url:
        raise ToolFailure("URL is required for type=url.")
    if type == "url":
        _reject_hostile_url(url)

    # Preserve current console/network messages before navigation
    _preserve_on_navigation()

    import nodriver.cdp.page as cdp_page

    async def _on_javascript_dialog(event: cdp_page.JavascriptDialogOpening):
        dialog_type = getattr(getattr(event, "type_", None), "value", getattr(event, "type_", None))
        if str(dialog_type).lower() != "beforeunload":
            return
        await tab.send(
            cdp_page.handle_java_script_dialog(
                accept=(handle_before_unload == "accept"),
            )
        )

    await tab.send(cdp_page.enable())
    tab.add_handler(cdp_page.JavascriptDialogOpening, _on_javascript_dialog)

    # Inject init script if provided (runs before page scripts on next navigation)
    if init_script:
        await tab.send(cdp_page.add_script_to_evaluate_on_new_document(source=init_script))

    note = ""

    async def _navigate() -> None:
        nonlocal note
        if type == "url":
            if not url:
                raise ValueError("URL is required for type=url.")
            note = await _navigate_same_tab(tab, url)
        elif type == "back":
            await tab.back()
            await tab
        elif type == "forward":
            await tab.forward()
            await tab
        elif type == "reload":
            await tab.reload(ignore_cache=ignore_cache)
            await tab

    try:
        device_results: list[str] = []
        if device:
            device_results = await _apply_device_preset(tab, device)

        await _await_with_timeout(_navigate(), timeout, f"Navigation ({type})")
        # Auto-enable network collection on navigated tab.
        await _auto_enable_network_collection(tab)
        await _auto_enable_dialog_tracking(tab)
        await _auto_enable_proxy_auth(tab)
        # Page.navigate does not touch nodriver's cached TargetInfo, and reading
        # tab.target.url straight after it can still report the previous URL.
        await _refresh_targets(await _get_browser())
        pages = await _format_pages()
        suffix = f" (pre-navigation emulation: {', '.join(device_results)})" if device_results else ""
        return f"Navigated to {tab.target.url or 'about:blank'}{suffix}{note}{pages}"
    except Exception as e:
        raise ToolFailure(f"{e}")
    finally:
        tab.remove_handler(cdp_page.JavascriptDialogOpening, _on_javascript_dialog)


@tool(title="Open new page", open_world=True)
async def new_page(
    url: Annotated[
        str,
        Field(description=(
            'URL to load in the new tab, including the scheme. Defaults to '
            '"about:blank" for an empty tab.'
        )),
    ] = "about:blank",
    background: Annotated[
        bool,
        Field(description=(
            "Open the tab without focusing it, leaving the current page selected. "
            "Default false, which focuses the new page and makes it the target of "
            "all following tool calls."
        )),
    ] = False,
    isolated_context: Annotated[
        str,
        Field(description=(
            "Open the page in a named isolated browser context — its own cookie jar "
            "and storage, comparable to a separate incognito window. Pages given the "
            "same name share that context; different names are fully isolated from "
            "each other. Use it to hold several logins to one site at once. Empty "
            "string uses the normal shared context."
        )),
    ] = "",
    timeout: TimeoutMs = 0,
    device: DevicePreset = "",
) -> str:
    """Open a new browser tab and load a URL.

    Chrome always starts with one tab, so the first call here reuses that empty
    startup tab rather than leaving a stray blank page behind for the rest of
    the session. A blank tab sitting among others is left alone, and an isolated
    context always gets a target of its own.

    Unless `background` is set, the new page becomes the selected page for every
    subsequent tool call.

    Passing `device` applies emulation before the first real request, so mobile
    signals are present from the very first byte — which calling emulate_device
    afterwards cannot achieve.
    """
    global _selected_target_id
    if device and _resolve_device_preset(device) is None:
        supported = ", ".join(sorted(_DEVICE_PRESETS))
        raise ToolFailure(f"Unknown device preset '{device}'. Supported presets: {supported}")
    _reject_hostile_url(url)

    browser = await _get_browser()
    previous_tab = await _active_tab()
    initial_url = "about:blank" if device and url != "about:blank" else url

    # Chrome always comes up with one tab. Opening a second one on top of that
    # empty startup tab leaves a stray blank page behind for the rest of the
    # session, so reuse it instead. Only when it is the sole tab and genuinely
    # empty — never silently navigate away from a page that has content.
    # An isolated context needs its own target, so it is excluded.
    reuse_tab = None
    if not isolated_context and len(browser.tabs) == 1:
        only_tab = browser.tabs[0]
        if only_tab.target and _is_blank_url(only_tab.target.url):
            # TargetInfo events may lag behind a completed navigation. Confirm
            # against the actual document before replacing what looks blank in
            # the cache, or two rapid new_page calls can overwrite the first.
            import nodriver.cdp.page as cdp_page
            frame_tree = await only_tab.send(cdp_page.get_frame_tree())
            if _is_blank_url(frame_tree.frame.url):
                reuse_tab = only_tab

    try:
        if reuse_tab is not None:
            tab = reuse_tab
            # Arm before the first request, not after: a proxy challenge on this
            # navigation has to be answerable, and nothing can answer one that has
            # already been refused.
            await _auto_enable_proxy_auth(tab)
            if not _is_blank_url(initial_url):
                # _navigate_same_tab, not tab.get: the latter re-attaches and
                # mints a new CDP session, stranding every domain enabled on this
                # tab — the same churn navigate_page was moved off.
                await _await_with_timeout(
                    _navigate_same_tab(tab, initial_url), timeout, f"Navigate to {initial_url}"
                )
        else:
            tab = await _open_new_tab(
                browser,
                url=initial_url,
                background=background,
                isolated_context=isolated_context,
                timeout=timeout,
            )

        # Auto-enable network collection on new tab.
        await _auto_enable_network_collection(tab)
        # And the Page domain, or a modal dialog on this tab could never be
        # answered — handle_dialog would report that none is showing.
        await _auto_enable_dialog_tracking(tab)
        await _auto_enable_proxy_auth(tab)

        device_results: list[str] = []
        if device:
            device_results = await _apply_device_preset(tab, device)

        if url != initial_url:
            await _await_with_timeout(tab.get(url), timeout, f"Navigate new page to {url}")
            await _await_with_timeout(tab, timeout, "Wait for new page navigation")

        if background and previous_tab != tab:
            await previous_tab.activate()
        elif not background and tab.target:
            # Foreground new page becomes the selected context for later tools.
            _selected_target_id = str(tab.target.target_id)

        pages = await _format_pages()
        suffix = f" (pre-navigation emulation: {', '.join(device_results)})" if device_results else ""
        verb = "Reused the empty startup tab for" if reuse_tab is not None else "Opened new page:"
        return f"{verb} {tab.target.url or 'about:blank'}{suffix}{pages}"
    except Exception as e:
        raise ToolFailure(f"Opening new page: {e}")


@tool(title="Start performance trace")
async def performance_start_trace(
    reload: Annotated[
        bool,
        Field(description=(
            "Reload the page after starting the trace so the recording covers page "
            "load. Default true, which is what you want for load performance; set "
            "false to profile the page as it currently stands."
        )),
    ] = True,
    auto_stop: Annotated[
        bool,
        Field(description=(
            "Record for about 5 seconds, then stop and return the result in this same "
            "call. Default true. Set false to control the window yourself and end it "
            "with performance_stop_trace."
        )),
    ] = True,
    file_path: Annotated[
        str,
        Field(description=(
            "Write the raw trace JSON to this local path. Omit to get only the "
            "collected event count back."
        )),
    ] = "",
) -> str:
    """Record a Chrome performance trace of page load or interaction.

    Captures the same DevTools timeline categories the Performance panel uses:
    rendering, scripting, loading, screenshots and the V8 CPU profile.

    With the defaults (reload + auto_stop) this is one self-contained call that
    reloads, records for ~5s and returns. Only one trace can run at a time.

    Pass file_path to keep the data — without it you get just an event count,
    which confirms the trace ran but says nothing about what it measured. The
    output is raw trace JSON: load it via DevTools -> Performance -> Load profile.
    """
    global _tracing_active
    tab = await _active_tab()
    import nodriver.cdp.tracing as cdp_tracing

    if _tracing_active:
        raise ToolFailure("A trace is already running. Stop it first.")

    categories = [
        "-*", "blink.console", "blink.user_timing", "devtools.timeline",
        "disabled-by-default-devtools.screenshot",
        "disabled-by-default-devtools.timeline",
        "disabled-by-default-devtools.timeline.frame",
        "disabled-by-default-devtools.timeline.stack",
        "disabled-by-default-v8.cpu_profiler",
        "latencyInfo", "loading", "v8.execute", "v8",
    ]
    # ReportEvents, not ReturnAsStream: stop_trace collects the trace from
    # Tracing.dataCollected events, and ReturnAsStream never emits those — it
    # hands back a stream handle instead, so every trace came back empty.
    await tab.send(cdp_tracing.start(categories=",".join(categories), transfer_mode="ReportEvents"))
    _tracing_active = True

    if reload:
        await tab.reload()

    if auto_stop:
        await tab.sleep(5)
        return await performance_stop_trace(file_path=file_path)

    return "Trace started. Use performance_stop_trace to stop."


@tool(title="Stop performance trace")
async def performance_stop_trace(
    file_path: Annotated[
        str,
        Field(description=(
            'Write the raw trace JSON to this local path (e.g. "trace.json"), loadable '
            "in DevTools -> Performance. Omit to get only the event count."
        )),
    ] = "",
) -> str:
    """Stop the running performance trace and collect its data.

    Only needed when performance_start_trace was called with auto_stop=false —
    otherwise the trace has already ended and this returns an error.

    Waits up to 30 seconds for Chrome to flush its buffered events.
    """
    global _tracing_active
    tab = await _active_tab()
    import nodriver.cdp.tracing as cdp_tracing

    if not _tracing_active:
        raise ToolFailure("No trace is running.")

    trace_chunks = []

    async def on_data(event: cdp_tracing.DataCollected):
        trace_chunks.extend(event.value)

    tab.add_handler(cdp_tracing.DataCollected, on_data)

    done_event = asyncio.Event()

    async def on_complete(event: cdp_tracing.TracingComplete):
        done_event.set()

    tab.add_handler(cdp_tracing.TracingComplete, on_complete)
    await tab.send(cdp_tracing.end())

    try:
        await asyncio.wait_for(done_event.wait(), timeout=30)
    except asyncio.TimeoutError:
        pass

    _tracing_active = False
    tab.remove_handler(cdp_tracing.DataCollected, on_data)
    tab.remove_handler(cdp_tracing.TracingComplete, on_complete)

    result = f"Trace stopped. {len(trace_chunks)} events collected."

    if file_path:
        if trace_chunks:
            with open(file_path, "w") as f:
                json.dump(trace_chunks, f)
            result += f" Saved to {file_path}"
        else:
            # Silently not writing the file the caller asked for reads as success.
            result += f" Nothing was written to {file_path} — the trace was empty."

    return result


@tool(title="Press key", open_world=True)
async def press_key(
    key: Annotated[
        str,
        Field(description=(
            'A key or chord, e.g. "Enter", "Tab", "Escape", "ArrowDown", "a", '
            '"Control+A" or "Control+Shift+R". Modifiers are Control, Shift, Alt and '
            "Meta, joined with +. Named keys: Enter, Tab, Backspace, Delete, Escape, "
            "ArrowUp, ArrowDown, ArrowLeft, ArrowRight, Home, End, PageUp, PageDown, "
            "Space. Any single character works as itself."
        )),
    ],
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Send a key press or keyboard shortcut to the page.

    Goes to whatever currently holds focus, so click or fill the target element
    first — with nothing focused the key lands on the document body.

    Modifiers are held around the main key with the proper modifier bitmask, so
    real chords such as Control+A or Control+Shift+R register as shortcuts
    instead of arriving as unrelated key presses.

    For entering text use fill (replaces the field) or type_text (appends to it);
    this tool is for single keys and shortcuts.
    """
    tab = await _active_tab()
    import nodriver.cdp.input_ as cdp_input

    armed = await _arm_input_probe(tab)

    parts = key.split("+")
    target_key = parts[-1]
    modifier_names = [p for p in parts[:-1] if p in _MODIFIER_KEYS]

    modifiers = 0
    for m in modifier_names:
        modifiers |= _MODIFIER_BITS[m]

    ki = _key_descriptor(target_key)

    # Press each modifier down, accumulating the active bitmask.
    held = 0
    for m in modifier_names:
        held |= _MODIFIER_BITS[m]
        await tab.send(cdp_input.dispatch_key_event(
            type_="keyDown", key=m, modifiers=held,
            windows_virtual_key_code=_MODIFIER_VK.get(m, 0),
        ))

    # Press the target key WITH the modifier mask applied, so shortcuts such as
    # Control+A / Control+Shift+R actually register (a bare Control keyDown alone
    # does not make the browser treat the next key as a chord).
    down: dict[str, Any] = {"type_": "keyDown", "key": ki["key"], "modifiers": modifiers}
    up: dict[str, Any] = {"type_": "keyUp", "key": ki["key"], "modifiers": modifiers}
    if ki.get("code"):
        down["code"] = up["code"] = ki["code"]
    if ki.get("vk"):
        down["windows_virtual_key_code"] = up["windows_virtual_key_code"] = ki["vk"]
    # Emit text only for a bare printable key (no modifiers other than Shift).
    if ki.get("text") and not (modifiers & ~_MODIFIER_BITS["Shift"]):
        down["text"] = ki["text"]
    await tab.send(cdp_input.dispatch_key_event(**down))
    await tab.send(cdp_input.dispatch_key_event(**up))

    # Release modifiers in reverse order.
    for m in reversed(modifier_names):
        held &= ~_MODIFIER_BITS[m]
        await tab.send(cdp_input.dispatch_key_event(
            type_="keyUp", key=m, modifiers=held,
            windows_virtual_key_code=_MODIFIER_VK.get(m, 0),
        ))

    result = f"Pressed {key}"
    result += await _input_delivery_note(tab, armed)
    result += await _maybe_snapshot(include_snapshot)
    return result


@tool(title="Resize page", idempotent=True)
async def resize_page(
    width: Annotated[int, Field(gt=0, description="Target page width in CSS pixels.")],
    height: Annotated[int, Field(gt=0, description="Target page height in CSS pixels.")],
) -> str:
    """Resize the browser window so the page gets the given dimensions.

    Moves the actual OS window, which is what you want for responsive-layout
    checks that should also come out right in a screenshot.

    To emulate a viewport size without touching the window — including device
    pixel ratio, the mobile flag and touch — use emulate's `viewport` parameter
    or emulate_device. Those are what a site's media queries and fingerprinting
    read as a genuine device change.
    """
    tab = await _active_tab()
    await tab.set_window_size(width=width, height=height)
    return f"Resized to {width}x{height}."


@tool(title="Scroll page", open_world=True)
async def scroll_page(
    direction: Annotated[Literal["up", "down"], Field(description="Direction to scroll.")] = "down",
    amount: Annotated[
        int,
        Field(gt=0, description=(
            "How far to scroll, as a percentage of the viewport height — 25 is a "
            "quarter screen, 100 a full screen."
        )),
    ] = 50,
) -> str:
    """Scroll the page up or down by a percentage of the viewport.

    The way to trigger lazy-loaded content and infinite scroll; take a fresh
    take_snapshot afterwards to see what was added.

    The response reports how far the page actually moved and whether the end has
    been reached, so a scroll loop has something to stop on: "did not move" means
    you are at the end, and a page height that keeps growing means more content
    is still loading.

    To bring one known element into view, scroll_to_selector is more precise.
    `click` already scrolls to its target, so no scrolling is needed before it.
    """
    tab = await _active_tab()
    probe = (
        "[Math.round(window.scrollY),"
        " Math.round(Math.max(0, document.documentElement.scrollHeight"
        " - window.innerHeight))]"
    )
    before = await _eval_value(tab, probe)
    if direction == "down":
        await tab.scroll_down(amount)
    else:
        await tab.scroll_up(amount)
    await tab
    after = await _eval_value(tab, probe)

    # Reporting only "Scrolled down 50%" is the same string whether the page
    # moved a full screen or was already pinned at the bottom, which makes an
    # infinite-scroll loop impossible to terminate.
    if not (isinstance(before, list) and isinstance(after, list)):
        return f"Scrolled {direction} {amount}%."

    y0, y1 = before[0], after[0]
    max0, max1 = before[1], after[1]
    moved = y1 - y0
    msg = f"Scrolled {direction} {amount}%: y {y0} -> {y1} of {max1}."
    if moved == 0:
        edge = "bottom" if direction == "down" else "top"
        msg += f" The page did not move — already at the {edge}."
    if max1 > max0:
        msg += f" Page grew by {max1 - max0}px while scrolling (lazy content still loading)."
    elif moved != 0 and y1 >= max1:
        msg += " Reached the bottom."
    return msg


@tool(title="Select page", idempotent=True)
async def select_page(
    page_id: Annotated[
        int, Field(ge=0, description="Index of the page to select, as listed by list_pages.")
    ],
    bring_to_front: Annotated[
        bool,
        Field(description=(
            "Also focus the tab in the real browser window. Default true. Many pages "
            "pause animations, timers and media while backgrounded, so leave this on "
            "unless you specifically want the page to stay hidden."
        )),
    ] = True,
) -> str:
    """Choose which open tab every subsequent tool call acts on.

    Without a selection, tools act on the most recently opened tab. Selecting
    makes that choice explicit and sticky — needed when a click opened a tab you
    now want to drive, or when working across several sites at once.

    Indices come from list_pages and shift as tabs open and close, so the
    response lists them again. If the selected tab is later closed, the
    selection is dropped and the default applies again.
    """
    global _selected_target_id
    browser = await _get_browser()
    if page_id < 0 or page_id >= len(browser.tabs):
        raise ToolFailure(f"Invalid page_id {page_id}, have {len(browser.tabs)} tabs.")
    tab = browser.tabs[page_id]
    _selected_target_id = str(tab.target.target_id) if tab.target else None
    if bring_to_front:
        await tab.activate()
    await tab
    pages = await _format_pages()
    return f"Selected page [{page_id}]: {tab.target.url}{pages}"


@tool(title="Set cookie", idempotent=True)
async def set_cookie(
    name: Annotated[str, Field(description="Cookie name.")],
    value: Annotated[str, Field(description="Cookie value.")],
    domain: Annotated[
        str,
        Field(description=(
            'Domain the cookie belongs to, e.g. "example.com". A leading dot '
            '(".example.com") makes it apply to subdomains as well.'
        )),
    ],
    path: Annotated[
        str,
        Field(description='URL path the cookie is scoped to. "/" covers the whole site.'),
    ] = "/",
    secure: Annotated[
        bool,
        Field(description=(
            "Send the cookie over HTTPS only. Browsers require this for any cookie "
            "with SameSite=None."
        )),
    ] = False,
) -> str:
    """Set a single browser cookie.

    Useful for injecting a known session token, consent flag or A/B bucket
    without walking through a login flow.

    This creates a session cookie: no expiry, gone when the browser closes. To
    restore a full cookie set including expiry and SameSite, use load_session.
    Cookies are browser-wide, not per tab.
    """
    tab = await _active_tab()
    import nodriver.cdp.network as cdp_net
    success = await tab.send(cdp_net.set_cookie(
        name=name, value=value, domain=domain, path=path, secure=secure,
    ))
    return f"Cookie '{name}' set." if success else f"Failed to set cookie '{name}'."


@tool(title="Set localStorage", idempotent=True)
async def set_local_storage(
    items: Annotated[
        dict[str, str],
        Field(description=(
            'Key-value pairs to write, e.g. {"token": "abc", "locale": "de"}. Values '
            "must be strings — JSON-encode anything structured yourself."
        )),
    ],
) -> str:
    """Write entries into the current page's localStorage.

    Merges into what is already there rather than clearing it. Handy for setting
    feature flags, consent state or auth tokens before the page's own scripts
    read them.

    localStorage is scoped per origin, so navigate to the site first — writing
    on about:blank goes nowhere. Most pages read these values only at startup,
    so reload after setting them.
    """
    tab = await _active_tab()
    await tab.set_local_storage(items)
    return f"Set {len(items)} localStorage items."


@tool(title="Take heap snapshot")
async def take_memory_snapshot(
    file_path: Annotated[
        str,
        Field(description=(
            "Local path to write the .heapsnapshot file to. Open it in DevTools -> "
            "Memory -> Load profile."
        )),
    ],
) -> str:
    """Capture a V8 heap snapshot of the page, for memory-leak debugging.

    Writes the raw .heapsnapshot file for Chrome DevTools -> Memory -> Load. The
    usual workflow is two snapshots taken around a suspect interaction, then
    comparing retained objects between them.

    On a heavy page a snapshot can be hundreds of megabytes and take several
    seconds; the response reports the resulting file size.
    """
    tab = await _active_tab()
    import nodriver.cdp.heap_profiler as cdp_heap

    chunks = []

    async def on_chunk(event: cdp_heap.AddHeapSnapshotChunk):
        chunks.append(event.chunk)

    tab.add_handler(cdp_heap.AddHeapSnapshotChunk, on_chunk)
    await tab.send(cdp_heap.take_heap_snapshot(report_progress=False))
    tab.remove_handler(cdp_heap.AddHeapSnapshotChunk, on_chunk)

    data = "".join(chunks)
    with open(file_path, "w") as f:
        f.write(data)

    size_mb = round(len(data) / 1024 / 1024, 2)
    return f"Heap snapshot saved to {file_path} ({size_mb} MB)."


@tool(title="Take screenshot", read_only=True)
async def take_screenshot(
    full_page: Annotated[
        bool,
        Field(description=(
            "Capture the whole scrollable page rather than just the visible viewport. "
            "Cannot be combined with `uid`."
        )),
    ] = False,
    format: Annotated[
        Literal["png", "jpeg", "webp"],
        Field(description=(
            'Image format. "png" is lossless and the default; "jpeg" or "webp" with a '
            "quality setting are far smaller, which matters for full-page captures."
        )),
    ] = "png",
    quality: Annotated[
        int,
        Field(ge=0, le=100, description=(
            "Compression quality from 1 to 100, for jpeg and webp only. Ignored for "
            "png. 0 leaves Chrome's default."
        )),
    ] = 0,
    uid: Annotated[
        str,
        Field(description=(
            "Capture just this element, using a uid from find_elements or take_snapshot. "
            "Cannot be combined with full_page. Empty string captures the page."
        )),
    ] = "",
    file_path: Annotated[
        str,
        Field(description=(
            "Write the image to this local path. Omit to get a base64 data URL inline "
            "in the response — that is expensive, so prefer a file for full-page or "
            "high-DPR captures."
        )),
    ] = "",
) -> str:
    """Capture the page, the viewport or a single element as an image.

    Do NOT use this to read a page. take_snapshot gives you the same content as
    searchable text, is dramatically smaller, and yields the uids every
    interaction tool needs. Use a screenshot only when you genuinely need
    pixels: layout and styling checks, visual regression, or text that exists
    only inside an image.

    Element capture needs a uid from the current snapshot. Without file_path the
    image is returned inline as a base64 data URL.
    """
    tab = await _active_tab()
    import nodriver.cdp.page as cdp_page

    if uid and full_page:
        raise ToolFailure("Cannot use both uid and full_page together.")

    clip = None
    if uid:
        try:
            import nodriver.cdp.dom as cdp_dom
            backend_node_id = await _checked_backend_id(tab, uid)
            model = await tab.send(cdp_dom.get_box_model(
                backend_node_id=cdp_dom.BackendNodeId(backend_node_id)
            ))
            quad = model.content
            x = min(quad[0], quad[2], quad[4], quad[6])
            y = min(quad[1], quad[3], quad[5], quad[7])
            w = max(quad[0], quad[2], quad[4], quad[6]) - x
            h = max(quad[1], quad[3], quad[5], quad[7]) - y
            clip = cdp_page.Viewport(x=x, y=y, width=w, height=h, scale=1)
        except Exception as e:
            raise ToolFailure(f"Getting element bounds for uid={uid}: {e}")

    kwargs = {"format_": format, "capture_beyond_viewport": full_page}
    if quality and format in ("jpeg", "webp"):
        kwargs["quality"] = quality
    if clip:
        kwargs["clip"] = clip

    result = await tab.send(cdp_page.capture_screenshot(**kwargs))

    if file_path:
        with open(file_path, "wb") as f:
            f.write(base64.b64decode(result))
        return f"Screenshot saved to {file_path}."
    else:
        return f"data:image/{format};base64,{result}"


class _AXTree(NamedTuple):
    nodes: dict[str, Any]
    children: dict[str, list[str]]
    roots: list[str]
    loaders: dict[str, str]
    unsearched_loaders: set[str]


async def _read_ax_tree(tab: uc.Tab, include_frames: bool) -> _AXTree:
    """Collect Chrome's accessibility nodes, child links, roots and document loaders."""
    import nodriver.cdp.accessibility as cdp_a11y
    import nodriver.cdp.dom as cdp_dom
    import nodriver.cdp.page as cdp_page

    # Pin document generations before fetching nodes. A navigation during the
    # read may make this result stale, but must never label old controls as new.
    try:
        frame_entries = await _frame_list(tab)
    except Exception:
        frame_entries = []
    nodes = list(await tab.send(cdp_a11y.get_full_ax_tree()))

    # Chrome builds its AXObjectCache lazily, so a snapshot taken the instant a
    # navigation returns yields exactly one node with no children — and the tool
    # cannot tell that from a genuinely empty page. Give it a moment and ask again
    # rather than reporting a blank document.
    if len(nodes) <= 1:
        for _ in range(10):
            await asyncio.sleep(0.1)
            retry = list(await tab.send(cdp_a11y.get_full_ax_tree()))
            if len(retry) > 1:
                nodes = retry
                break

    # Chrome's AX tree stops at every frame boundary, so an iframe used to appear
    # as a childless node and everything inside it — payment fields, consent
    # walls, embedded editors — was unreachable. getFullAXTree takes a frame_id,
    # so each frame's tree is fetched and spliced under the node that owns it.
    #
    # uids need no special handling: this server disables site isolation, so a
    # child frame's backendNodeIds resolve through the same session, and click,
    # fill and evaluate_script work on them unchanged.
    # Which document each node came from. It has to be tracked per node rather
    # than read off the node itself: CDP sets frameId only on the root of a
    # document, so every child would otherwise share one empty key and collide
    # across documents exactly as before. The tree fetched above belongs to the
    # main frame; each spliced frame tree below is tagged with its own.
    main_loader = frame_entries[0].get("loader_id", "") if frame_entries else ""
    node_loader: dict[str, str] = {n.node_id: main_loader for n in nodes}

    frame_roots: dict[str, list] = {}
    if include_frames:
        try:
            for entry in frame_entries[1:]:
                try:
                    sub = list(await tab.send(
                        cdp_a11y.get_full_ax_tree(frame_id=cdp_page.FrameId(entry["frame_id"]))
                    ))
                except Exception:
                    continue
                if not sub:
                    continue
                child_ids = {c for n in sub for c in (n.child_ids or [])}
                roots = [n.node_id for n in sub if n.node_id not in child_ids]
                nodes.extend(sub)
                for n in sub:
                    node_loader[n.node_id] = entry.get("loader_id", "")
                frame_roots[entry["frame_id"]] = roots
        except Exception:
            pass

    # Build a lookup: node_id -> AXNode
    node_map: dict[str, Any] = {}
    for node in nodes:
        node_map[node.node_id] = node

    # Build tree structure
    children_map: dict[str, list[str]] = {}
    root_ids: list[str] = []
    nodes_with_parent: set[str] = set()
    for node in nodes:
        if node.child_ids:
            children_map[node.node_id] = list(node.child_ids)
            for cid in node.child_ids:
                nodes_with_parent.add(cid)

    # Attach each frame's tree to the <iframe> that owns it, so the result is one
    # document rather than several disconnected ones. DOM.getFrameOwner gives the
    # owning element's backendNodeId, which the parent tree already carries.
    if frame_roots:
        backend_to_ax: dict[Any, str] = {}
        for node in nodes:
            backend = getattr(node, "backend_dom_node_id", None)
            if backend is not None:
                backend_to_ax.setdefault(backend, node.node_id)
        for frame_id, roots in frame_roots.items():
            try:
                owner = await tab.send(cdp_dom.get_frame_owner(cdp_page.FrameId(frame_id)))
                backend_id = owner[0] if isinstance(owner, tuple) else owner
                owner_ax = backend_to_ax.get(backend_id)
            except Exception:
                owner_ax = None
            if owner_ax is None:
                continue
            children_map.setdefault(owner_ax, []).extend(roots)
            nodes_with_parent.update(roots)

    for node in nodes:
        if node.node_id not in nodes_with_parent:
            root_ids.append(node.node_id)

    unsearched = {f["loader_id"] for f in frame_entries[1:]
                  if f.get("loader_id") and f["frame_id"] not in frame_roots}
    return _AXTree(node_map, children_map, root_ids, node_loader, unsearched)


def _assign_ax_uids(
    tab: uc.Tab, tree: _AXTree
) -> tuple[dict[str, str], dict[str, _ElementRef]]:
    """Share a stable identity across both the full snapshot and targeted searches."""
    global _snapshot_id
    _snapshot_id += 1
    id_counter = 0
    uid_map: dict[str, str] = {}
    seen_unique_ids: set[str] = set()
    target = _target_key(tab)
    # Excluding an iframe from a search should not invalidate an already
    # returned control inside its still-live document.
    retained = {
        uid: ref for uid, ref in _uid_to_element.items()
        if ref.target == target and ref.loader in tree.unsearched_loaders
    }
    elements = retained.copy()

    for node in tree.nodes.values():
        frame_id = str(node.frame_id) if node.frame_id else ""
        backend_id = str(node.backend_dom_node_id) if node.backend_dom_node_id else ""
        # The loader id is what makes this a *document* identity rather than a
        # frame identity. Without it a reload or a navigation hands the next
        # document the backendNodeIds the last one used, and a uid the agent is
        # still holding silently retargets onto an unrelated element — a click
        # that reports success and hits the wrong thing.
        loader_id = tree.loaders.get(node.node_id, "")
        has_identity = bool(target and loader_id and (frame_id or backend_id))
        unique_id = f"{target}_{frame_id}_{loader_id}_{backend_id}"

        if has_identity and unique_id in _unique_id_to_mcp_id:
            uid_map[node.node_id] = _unique_id_to_mcp_id[unique_id]
        else:
            new_uid = f"{_snapshot_id}_{id_counter}"
            id_counter += 1
            uid_map[node.node_id] = new_uid
            if has_identity:
                _unique_id_to_mcp_id[unique_id] = new_uid

        if has_identity:
            seen_unique_ids.add(unique_id)

        # Record uid -> backend_node_id mapping for element resolution
        if has_identity and node.backend_dom_node_id:
            assigned_uid = uid_map[node.node_id]
            elements[assigned_uid] = _ElementRef(target, loader_id, int(node.backend_dom_node_id))

    # Clean up stale mappings
    stale_keys = [k for k, uid in _unique_id_to_mcp_id.items()
                  if k not in seen_unique_ids and uid not in retained]
    for k in stale_keys:
        del _unique_id_to_mcp_id[k]

    return uid_map, elements


def _publish_ax_elements(elements: dict[str, _ElementRef], shown: set[str]) -> None:
    """Keep live references already shown, even if a later read folds or excludes them."""
    visible = _uid_to_element.keys() | shown
    _uid_to_element.clear()
    _uid_to_element.update({uid: ref for uid, ref in elements.items() if uid in visible})


def _ax_text(value: Any) -> str:
    return " ".join(str(value.value).split()) if value and value.value else ""


def _quoted_ax_label(text: str) -> str:
    if len(text) > 120:
        text = text[:119] + "…"
    return json.dumps(text, ensure_ascii=False)


_AX_CONTEXT_ROLES = {
    "dialog", "alertdialog", "form", "region", "navigation", "main",
    "group", "article", "complementary", "toolbar", "menu", "table", "grid",
}


def _match_context(
    node_id: str, nodes: dict[str, Any], children: dict[str, list[str]],
    parents: dict[str, str],
) -> str:
    """Prefer a labelled container, otherwise use the preceding sibling heading."""
    heading = ""
    scope = ""
    while node_id in parents:
        parent_id = parents[node_id]
        parent = nodes[parent_id]
        role = _ax_text(parent.role)
        name = _ax_text(parent.name)
        if role.casefold() == "iframe":
            frame = f"iframe {_quoted_ax_label(name)}" if name else "iframe"
            context = scope or heading
            return f"{frame} / {context}" if context else frame
        if not parent.ignored and not scope and name and role.casefold() in _AX_CONTEXT_ROLES:
            scope = f"{role} {_quoted_ax_label(name)}"
        if not heading and not scope:
            for sibling_id in children.get(parent_id, []):
                if sibling_id == node_id:
                    break
                sibling = nodes.get(sibling_id)
                if sibling and not sibling.ignored and _ax_text(sibling.role) == "heading":
                    label = _ax_text(sibling.name)
                    if label:
                        heading = f"heading {_quoted_ax_label(label)}"
        node_id = parent_id
    return scope or heading


@tool(title="Find elements by role or name", read_only=True)
async def find_elements(
    role: Annotated[str, Field(description="Exact accessibility role, e.g. button, link or textbox.")] = "",
    name: Annotated[str, Field(description="Accessible name or label, e.g. Save changes.")] = "",
    exact: Annotated[bool, Field(description="Match the whole name. Set false for a substring.")] = True,
    limit: Annotated[int, Field(ge=1, le=50, description="Maximum returned matches (1–50).")] = 10,
    include_frames: Annotated[bool, Field(description="Search iframe contents as well.")] = True,
) -> str:
    """Find elements on the selected page and return uids for click, fill and other actions.

    Supply a role, a name or both. Matching ignores case and repeated whitespace.
    Names come from Chrome's accessibility tree, including ARIA labels. A name-only
    search omits static text nodes that echo a control. Use role="StaticText" to
    find those. Results include disabled state and available context. If matches
    are ambiguous, inspect their context or take_snapshot before acting.
    """
    role = role.strip().casefold()
    name = " ".join(name.split()).casefold()
    if not role and not name:
        raise ToolFailure("Supply a role or an accessible name; use take_snapshot for an overview.")

    tab = await _active_tab()
    tree = await _read_ax_tree(tab, include_frames)
    nodes, children = tree.nodes, tree.children
    if not _target_key(tab) or not any(tree.loaders.values()):
        raise ToolFailure("Could not verify the current document. Retry find_elements once the page has loaded.")
    uids, elements = _assign_ax_uids(tab, tree)
    parents = {child: parent for parent, kids in children.items() for child in kids}
    lines: list[str] = []
    matched_uids: set[str] = set()
    total = 0
    for node_id, node in nodes.items():
        if node.ignored or not node.backend_dom_node_id:
            continue
        node_role = _ax_text(node.role)
        if node_role in _SKIP_ROLES or (not role and node_role in ("StaticText", "RootWebArea")):
            continue
        if role and node_role.casefold() != role:
            continue
        node_name = _ax_text(node.name)
        folded = node_name.casefold()
        if name and (name not in folded or (exact and name != folded)):
            continue
        total += 1
        if len(lines) >= limit:
            continue
        uid = uids[node_id]
        if uid not in elements:
            raise ToolFailure("Could not verify a matching element's document. Retry find_elements once the page has loaded.")
        line = f"uid={uid} {node_role} {_quoted_ax_label(node_name)}"
        if any(str(getattr(p.name, "value", p.name)) == "disabled"
               and p.value and p.value.value in (True, "true") for p in (node.properties or [])):
            line += " [disabled]"
        context = _match_context(node_id, nodes, children, parents)
        if context:
            line += f" in {context}"
        lines.append(line)
        matched_uids.add(uid)

    # Keep previously shown, still-live controls addressable across narrow
    # searches, without publishing any unshown node or retaining stale ids.
    _publish_ax_elements(elements, matched_uids)
    summary = f"{total} match" if total == 1 else f"{total} matches"
    if total > len(lines):
        summary += f" (showing {len(lines)}; narrow the role or name)"
    return "\n".join([summary, *lines])


@tool(title="Take page snapshot", read_only=True)
async def take_snapshot(
    verbose: Annotated[
        bool,
        Field(description=(
            "Return the complete accessibility tree, including nodes normally filtered "
            "out as noise and containers that are otherwise collapsed. Much larger — "
            "use it only when an element you need is missing from the default output."
        )),
    ] = False,
    file_path: Annotated[
        str,
        Field(description=(
            "Write the snapshot to this local path instead of returning it — useful "
            "for very large pages you intend to search rather than read in full."
        )),
    ] = "",
    include_frames: Annotated[
        bool,
        Field(description=(
            "Also read the page's iframes and splice each one in under the element "
            "that hosts it. On by default, because Chrome's accessibility tree stops "
            "at a frame boundary and anything inside an iframe would otherwise be "
            "invisible. Set false on a page with many frames to keep the output small."
        )),
    ] = True,
) -> str:
    """Read the page's accessibility tree as compact text, with element uids.

    Use find_elements for a known role or name. Use this overview to discover
    available controls, roles, names, values and states. Pass a uid to click,
    fill, hover, drag or upload_file. Repeat the search or snapshot if it goes
    stale. Unchanged elements keep their uids across searches and snapshots.

    Includes frames and omits presentational nodes by default. Relative links
    use the root URL as their base. Inline output is capped at 200 000 characters;
    file_path writes the full snapshot. For plain text, use get_page_content.
    """
    tab = await _active_tab()
    tree = await _read_ax_tree(tab, include_frames)
    node_map, children_map, root_ids = tree.nodes, tree.children, tree.roots

    # Read the origin before assigning uids, so concurrent calls cannot interleave
    # their generation and publication while waiting for the browser.
    try:
        page_origin = str(await _evaluate_value(tab, "location.origin") or "")
    except Exception:
        page_origin = ""
    if page_origin in ("null", "about:blank"):
        page_origin = ""
    uid_map, elements = _assign_ax_uids(tab, tree)

    # The global uid -> backend map is published *after* rendering, and only for
    # the uids that actually made it into the output. A uid is a promise that the
    # agent can act on something it was shown; handing out ids for nodes the
    # renderer folds away (unnamed wrappers, text merged into a parent line,
    # names repeated from the parent) makes uids the agent never saw addressable,
    # and those are exactly the ones that resolve to something unexpected.
    emitted_uids: set[str] = set()

    def _text_leaf(node_id: str) -> str | None:
        """The text of a StaticText node, or None if this is not one.

        StaticText always carries InlineTextBox children, which are rendered
        away as Chrome internals. Treating it as a leaf only when `child_ids` is
        empty therefore never matches anything.
        """
        node = node_map.get(node_id)
        if node is None:
            return None
        role = str(node.role.value) if node.role and node.role.value else ""
        if role != "StaticText":
            return None
        for cid in node.child_ids or []:
            kid = node_map.get(cid)
            kid_role = str(kid.role.value) if kid is not None and kid.role and kid.role.value else ""
            if kid_role not in _SKIP_ROLES:
                return None
        return str(node.name.value) if node.name and node.name.value else ""

    def _repeats_parent_name(node_id: str, parent_name: str) -> bool:
        """Whether a StaticText child only echoes its parent's accessible name.

        A link's name is computed from exactly these children, so printing them
        again says nothing new. On a link-dense page they are a large share of
        the snapshot, paid for on every single call.
        """
        if not parent_name:
            return False
        text = _text_leaf(node_id)
        return bool(text) and text in parent_name

    def _format_node(node_id: str, depth: int) -> str:
        node = node_map.get(node_id)
        if node is None:
            return ""

        role = ""
        if node.role and node.role.value:
            role = str(node.role.value)

        # Skip ignored nodes in non-verbose mode (promote children)
        if not verbose and node.ignored:
            child_parts = []
            for cid in children_map.get(node_id, []):
                child_parts.append(_format_node(cid, depth))
            return "".join(child_parts)

        # Skip roles entirely (node + descendants) — Chrome internals
        if not verbose and role in _SKIP_ROLES:
            return ""

        # Collapse container roles (skip node, promote children at same depth).
        # A focusable one is kept even without a name: a contenteditable div has
        # role "generic", and collapsing it left only its text node behind, which
        # is not something fill or click can act on.
        if not verbose and role in _COLLAPSE_ROLES:
            name = ""
            if node.name and node.name.value:
                name = str(node.name.value)
            focusable = False
            for prop in node.properties or []:
                pname = prop.name.value if hasattr(prop.name, "value") else str(prop.name)
                if str(pname) == "focusable" and prop.value and prop.value.value:
                    focusable = True
                    break
            if not name and not focusable:
                child_parts = []
                for cid in children_map.get(node_id, []):
                    child_parts.append(_format_node(cid, depth))
                return "".join(child_parts)

        name = ""
        if node.name and node.name.value:
            name = str(node.name.value)

        # A node with no name of its own, holding nothing but text, costs two
        # lines to convey one thing. Fold the text into this line instead. This
        # is lossless: the same characters, one line fewer, and it is where most
        # of a table-heavy page's bulk sits.
        merged_children: set[str] = set()
        if not verbose and not name:
            kids = children_map.get(node_id, [])
            texts: list[str] = []
            for cid in kids:
                kid_text = _text_leaf(cid)
                if kid_text is None:
                    texts = []
                    break
                if kid_text:
                    texts.append(kid_text)
            if texts:
                name = " ".join(texts)
                merged_children = set(kids)

        value = ""
        if node.value and node.value.value:
            value = str(node.value.value)

        # option special handling (same as chrome-devtools-mcp)
        if role == "option" and name and not value:
            value = name

        # --- Collect properties (matching Puppeteer's exposed set) ---
        props: list[str] = []
        if node.properties:
            for prop in node.properties:
                pname = prop.name.value if hasattr(prop.name, "value") else str(prop.name)
                pval = prop.value.value if prop.value and prop.value.value is not None else None

                if pname in _EXCLUDED_PROPERTIES or pname in _SUPPRESS_PROPERTIES:
                    continue

                if pval is False or pval == "false":
                    continue

                mapped = _BOOL_PROPERTY_MAP.get(pname)
                if mapped and (pval is True or pval == "true"):
                    props.append(mapped)

                if pval is True or pval == "true":
                    props.append(pname)
                elif isinstance(pval, (str, int, float)) and pval != "":
                    # depth > 0: the root keeps its absolute URL, which is what
                    # makes the shortened ones reconstructible.
                    if (
                        pname == "url" and depth > 0 and page_origin
                        and isinstance(pval, str) and pval.startswith(page_origin)
                    ):
                        pval = pval[len(page_origin):] or "/"
                    props.append(f'{pname}="{pval}"')

        uid = uid_map[node_id]
        parts = []
        if uid in elements:
            emitted_uids.add(uid)
            parts.append(f"uid={uid}")
        indent = "  " * depth
        if role and role != "none":
            parts.append(role)
        elif role == "none" and verbose:
            parts.append("ignored")
        if name:
            parts.append(f'"{name}"')
        if value and value != name:
            parts.append(f'value="{value}"')
        parts.extend(props)

        line = f"{indent}{' '.join(parts)}\n"

        child_lines = []
        for cid in children_map.get(node_id, []):
            if cid in merged_children:
                continue
            if not verbose and _repeats_parent_name(cid, name):
                continue
            child_lines.append(_format_node(cid, depth + 1))

        return line + "".join(child_lines)

    output_parts = []
    for rid in root_ids:
        output_parts.append(_format_node(rid, 0))
    snapshot_text = "".join(output_parts)

    _publish_ax_elements(elements, emitted_uids)

    # file_path is the escape hatch for a page too large to put in the
    # conversation, so capping what gets written would leave no way to read a
    # big page at all. Only the inline path is capped.
    if file_path:
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(snapshot_text)
        return f"Snapshot saved to {file_path} ({len(snapshot_text)} chars)."

    if len(snapshot_text) > 200_000:
        snapshot_text = (
            snapshot_text[:200_000]
            + f"\n... (truncated at 200000 of {len(snapshot_text)} chars"
            " — pass file_path to get the whole tree)"
        )

    return snapshot_text


@tool(title="Type text", open_world=True)
async def type_text(
    text: Annotated[str, Field(description="The text to type, one character at a time.")],
    submit_key: Annotated[
        str,
        Field(description=(
            'Key to press once typing finishes, e.g. "Enter" to submit a search box or '
            '"Tab" to move to the next field. Empty string presses nothing.'
        )),
    ] = "",
) -> str:
    """Type text into whatever element currently has focus.

    Appends at the caret instead of replacing, and needs something focused
    already — click the field first, or use fill, which takes a uid, clears the
    field and needs no separate focus step.

    Prefer fill for ordinary form filling. Use type_text when you must add to
    existing content, or for widgets that only react to raw key events such as
    contenteditable, rich-text and canvas editors.
    """
    tab = await _active_tab()
    import nodriver.cdp.input_ as cdp_input

    focus = await _focused_description(tab)
    armed = await _arm_input_probe(tab)

    # What the focused editable holds now. Compared after typing, because
    # counting the characters *sent* and calling that success reports a clean
    # "Typed 9 characters into input#password" at a field that is readonly, is
    # capped by maxlength, or never had focus at all.
    read_value = (
        "(() => { const e = document.activeElement;"
        " if (!e) return null;"
        " if ('value' in e && typeof e.value === 'string') return e.value;"
        " if (e.isContentEditable) return e.textContent;"
        " return null; })()"
    )
    before_value = await _eval_value(tab, read_value)

    for char in text:
        await tab.send(cdp_input.dispatch_key_event(type_="keyDown", text=char))
        await tab.send(cdp_input.dispatch_key_event(type_="keyUp", text=char))

    # Read back before any submit key, which may navigate the field away.
    after_value = await _eval_value(tab, read_value)

    if submit_key:
        ki = _key_descriptor(submit_key)
        down: dict[str, Any] = {"type_": "keyDown", "key": ki["key"]}
        up: dict[str, Any] = {"type_": "keyUp", "key": ki["key"]}
        if ki.get("code"):
            down["code"] = up["code"] = ki["code"]
        if ki.get("vk"):
            down["windows_virtual_key_code"] = up["windows_virtual_key_code"] = ki["vk"]
        if ki.get("text"):
            down["text"] = ki["text"]
        await tab.send(cdp_input.dispatch_key_event(**down))
        await tab.send(cdp_input.dispatch_key_event(**up))

    result = f"Typed {len(text)} characters"
    if focus:
        result += f" into {focus}"
    if submit_key:
        result += f", then pressed {submit_key}"

    # Say what actually landed. A caller that is told 9 characters were typed
    # and then finds the field unchanged has no way to tell which step lied.
    if isinstance(before_value, str) and isinstance(after_value, str):
        accepted = len(after_value) - len(before_value)
        if after_value == before_value:
            result += (
                " — WARNING: the field did not change. It may be readonly or "
                "disabled, or the page rewrites what is typed. Nothing was entered."
            )
        elif text and accepted != len(text):
            result += (
                f" — but only {accepted} of {len(text)} characters were accepted "
                f"(the field now holds {len(after_value)}); a maxlength or an input "
                "mask is trimming them."
            )
    elif before_value is None:
        result += (
            " — note: nothing with an editable value had focus, so what arrived "
            "could not be verified. Click the field first, or use fill, which "
            "takes a uid and reads its result back."
        )

    result += await _input_delivery_note(tab, armed)
    return result


@tool(title="Upload file", open_world=True)
async def upload_file(
    uid: Annotated[
        str,
        Field(description=(
            'uid of the file input, or of the button, label or drop zone in front '
            "of it — the real <input type=\"file\"> is resolved from there. Comes "
            "from find_elements or take_snapshot."
        )),
    ],
    file_path: Annotated[
        str,
        Field(description="Absolute path to a local file on the machine running this server."),
    ],
    include_snapshot: IncludeSnapshot = False,
) -> str:
    """Attach a local file to a file input on the page.

    Sets the input's files directly over CDP, so no OS file-picker dialog ever
    opens — clicking an upload button normally would open one, and that blocks
    every further tool call until a human dismisses it.

    Chrome renders a file input with an internal shadow button, and that is what
    the accessibility tree exposes, so the uid you can see is usually not the
    input itself. This resolves to the real input: the element, one inside it,
    the input a label controls, or one just above in the tree.

    The result is read back. If the page's own uploader consumed the file
    straight away, the response says so, which is a successful upload rather
    than an empty input.
    """
    tab = await _active_tab()
    import nodriver.cdp.dom as cdp_dom

    if uid not in _uid_to_element:
        raise ToolFailure(f"Unknown uid '{uid}'. Take a new snapshot first.")
    if not os.path.isfile(file_path):
        raise ToolFailure(f"No such file: {file_path}")

    try:
        remote_obj = await _resolve_uid(tab, uid)
    except ValueError as e:
        raise ToolFailure(f"{e}")

    # Chrome renders <input type=file> with an internal shadow button, and that
    # is what the accessibility tree exposes. Addressing the uid directly makes
    # setFileInputFiles a silent no-op, so resolve to the real input first.
    located = await _call_function_on(
        tab,
        function_declaration=(
            "function() {"
            " const isFile = e => e && e.tagName === 'INPUT' && e.type === 'file';"
            " if (isFile(this)) return this;"
            " const own = this.querySelector && this.querySelector('input[type=file]');"
            " if (own) return own;"
            " if (this.control && isFile(this.control)) return this.control;"
            " const label = this.closest && this.closest('label');"
            " if (label && isFile(label.control)) return label.control;"
            " let n = this;"
            " for (let i = 0; i < 4 && n; i++) {"
            "   const found = n.querySelector && n.querySelector('input[type=file]');"
            "   if (found) return found;"
            "   n = n.parentElement;"
            " }"
            " return null; }"
        ),
        object_id=remote_obj.object_id,
    )
    if located is None or not getattr(located, "object_id", None):
        raise ToolFailure(
            f"uid={uid} is not a file input and none was found near it. "
            'Locate it with query_selector("input[type=file]") and use that element.'
        )

    try:
        await tab.send(cdp_dom.set_file_input_files(
            files=[file_path],
            object_id=located.object_id,
        ))
    except Exception as e:
        raise ToolFailure(f"Attaching {file_path}: {e}")

    # Read it back: the page's own JS may consume and reset the input, which is
    # a successful upload, but an empty input plus no reaction is not.
    check = await _call_function_on(
        tab,
        function_declaration=(
            "function() { return {n: this.files ? this.files.length : -1, "
            "name: this.files && this.files[0] ? this.files[0].name : null}; }"
        ),
        object_id=located.object_id,
        return_by_value=True,
    )
    attached = (check.value or {}) if check else {}
    count = attached.get("n", -1)

    result = f"Uploaded {file_path} to uid={uid}"
    if count == 0:
        result += " (the page consumed the file immediately, which is normal for uploaders that submit on change)"
    elif count > 0:
        result += f" — attached as {attached.get('name')}"
    result += await _maybe_snapshot(include_snapshot)
    return result


@tool(title="Wait for text", read_only=True, open_world=True)
async def wait_for(
    text: Annotated[
        list[str],
        Field(min_length=1, description=(
            "Texts to wait for — the wait ends as soon as any one of them appears. "
            'Passing both outcomes, e.g. ["Welcome back", "Login failed"], lets one '
            "call tell you which happened. Matching is a case-sensitive substring "
            "test against the page's visible text."
        )),
    ],
    timeout: Annotated[
        int, Field(gt=0, description="Maximum wait in milliseconds before giving up.")
    ] = 30000,
    include_snapshot: Annotated[
        bool, Field(description="Include the page snapshot on success. Set false for just the matched text.")
    ] = True,
) -> str:
    """Wait for any of the supplied texts to appear in the visible page text.

    After an action, set include_snapshot=False for a short confirmation of which
    text appeared. Leave it enabled when you also need an updated page overview.
    """
    tab = await _active_tab()
    timeout_s = timeout / 1000
    expression = (
        "(() => { const visible = (document.body || document.documentElement || {}).innerText;"
        f"return visible ? {json.dumps(text)}.findIndex(t => visible.includes(t)) : -1; }})()"
    )

    start = time.monotonic()
    last_error = ""
    while time.monotonic() - start < timeout_s:
        try:
            index = await _evaluate_value(tab, expression)
            if index >= 0:
                return f'Found text "{text[index]}" on page.' + await _maybe_snapshot(include_snapshot)
        except Exception as e:
            # A crashed renderer, a detached context or an open JS dialog are all
            # very different from "not there yet"; remember why so the timeout can
            # say which it was instead of blaming the wait.
            last_error = str(e)
        await asyncio.sleep(0.5)

    msg = f"Timeout: None of the texts {text} appeared within {timeout}ms."
    if last_error:
        msg += f" The page could not be read while waiting: {last_error}"
    return msg


# ---------------------------------------------------------------------------
# Session management helpers
# ---------------------------------------------------------------------------

_SESSIONS_DIR = os.path.join(_STATE_DIR, "sessions")


def _ensure_sessions_dir() -> str:
    os.makedirs(_SESSIONS_DIR, exist_ok=True)
    return _SESSIONS_DIR


@tool(title="Save session")
async def save_session(
    name: Annotated[
        str,
        Field(description=(
            'A human-readable name for this session, e.g. "github-logged-in". It '
            "forms the filename, with a timestamp appended so repeated saves never "
            "overwrite one another."
        )),
    ],
) -> str:
    """Save cookies, localStorage and open page URLs to a reusable file.

    This is how you keep a login obtained interactively, so a later run can skip
    the login flow entirely — restore it with load_session.

    Stored as JSON under ~/.nodriver-mcp/sessions/. That file holds live session
    tokens in plain text, so treat it as a credential.

    Only the current page's origin contributes localStorage. For a login meant
    to survive without an explicit restore step, a persistent profile
    (create_profile + use_profile) is the sturdier option.
    """
    tab = await _active_tab()
    browser = await _get_browser()
    import nodriver.cdp.storage as cdp_storage

    # 1. Collect all cookies. Storage.getCookies, not Network.getCookies: the
    # latter only answers for the tab it is sent to, so a session saved with
    # several logins open kept whichever site was selected and dropped the rest.
    raw_cookies = await tab.send(cdp_storage.get_cookies())
    cookies = []
    for c in raw_cookies:
        cookies.append({
            "name": c.name,
            "value": c.value,
            "domain": c.domain,
            "path": c.path,
            "secure": c.secure,
            "httpOnly": c.http_only,
            "sameSite": c.same_site.value if c.same_site else None,
            "expires": c.expires if c.expires else None,
        })

    # 2. Collect localStorage for the current page
    local_storage = {}
    try:
        ls_data = await tab.get_local_storage()
        if ls_data:
            local_storage = {k: v for k, v in ls_data.items()}
    except Exception:
        pass

    # 3. Collect open page URLs
    pages = [t.target.url for t in browser.tabs if t.target and t.target.url]

    # 4. Build session object
    session = {
        "name": name,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "current_url": tab.target.url if tab.target else "",
        "pages": pages,
        "cookies": cookies,
        "localStorage": local_storage,
    }

    # 5. Write to file
    _ensure_sessions_dir()
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    ts = time.strftime("%Y%m%d_%H%M%S")
    filename = f"{safe_name}_{ts}.json"
    filepath = os.path.join(_SESSIONS_DIR, filename)

    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(session, f, ensure_ascii=False, indent=2)

    return (
        f"Session '{name}' saved to {filepath}\n"
        f"  Cookies: {len(cookies)}\n"
        f"  localStorage items: {len(local_storage)}\n"
        f"  Open pages: {len(pages)}"
    )


@tool(title="Load session")
async def load_session(
    filename: Annotated[
        str,
        Field(description=(
            "Session filename as shown by list_sessions, or an absolute path to a "
            "session JSON file."
        )),
    ],
    restore_pages: Annotated[
        bool,
        Field(description=(
            "Also re-open the tabs that were open when the session was saved. Default "
            "false, which restores only cookies and localStorage."
        )),
    ] = False,
) -> str:
    """Restore cookies and localStorage from a saved session file.

    Use it at the start of a run to arrive already logged in. The page is first
    navigated to the saved origin so localStorage lands where it belongs, then
    reloaded so the restored cookies take effect.

    Cookies that no longer apply are skipped rather than failing the whole
    restore, and the response reports how many were actually restored. Expired
    tokens still leave you logged out, so check the page afterwards.
    """
    # Resolve file path
    if os.path.isabs(filename):
        filepath = filename
    else:
        filepath = os.path.join(_SESSIONS_DIR, filename)

    if not os.path.exists(filepath):
        return f"Session file not found: {filepath}"

    with open(filepath, "r", encoding="utf-8") as f:
        session = json.load(f)

    tab = await _active_tab()
    browser = await _get_browser()
    import nodriver.cdp.network as cdp_net

    # 1. Restore cookies.
    #
    # Every field goes through CookieParam.from_json rather than hand-built
    # kwargs: cdp_net.set_cookie(expires=...) calls expires.to_json(), so a raw
    # JSON float raised AttributeError for every single cookie — and because the
    # counter only advanced on success, the failure surfaced as a cheerful
    # "Cookies restored: 0" instead of an error.
    import nodriver.cdp.storage as cdp_storage

    saved_cookies = session.get("cookies", [])
    params: list[Any] = []
    for c in saved_cookies:
        entry = dict(c)
        # getCookies reports a session cookie as expires == -1. Sending that back
        # would set a cookie that expired in 1969; omitting the field is what
        # actually produces a session cookie.
        exp = entry.get("expires")
        if not isinstance(exp, (int, float)) or exp <= 0:
            entry.pop("expires", None)
        try:
            params.append(cdp_net.CookieParam.from_json(entry))
        except Exception as e:
            logger.warning("Skipping unusable cookie %s: %s", entry.get("name"), e)

    cookie_error = ""
    if params:
        try:
            await tab.send(cdp_storage.set_cookies(cookies=params))
        except Exception as e:
            cookie_error = str(e)
            logger.warning("Failed to restore cookies: %s", e)

    # Report what the browser actually holds, not how many calls did not raise.
    cookies_restored = 0
    try:
        wanted = {(c.get("name"), c.get("domain")) for c in saved_cookies}
        live = await tab.send(cdp_storage.get_cookies())
        cookies_restored = sum(1 for c in (live or []) if (c.name, c.domain) in wanted)
    except Exception as e:
        logger.warning("Could not verify restored cookies: %s", e)
        cookie_error = cookie_error or str(e)

    # 2. Navigate to the saved origin, then restore localStorage there.
    # The docstring promises this navigation unconditionally, and the reload in
    # step 4 is only meaningful if we are on the origin the cookies belong to.
    ls_items = session.get("localStorage", {})
    ls_restored = 0
    current_url = session.get("current_url", "")
    if current_url and current_url != "about:blank":
        try:
            await tab.get(current_url)
            await tab
        except Exception:
            pass
    if ls_items:
        try:
            await tab.set_local_storage(ls_items)
            ls_restored = len(ls_items)
        except Exception as e:
            logger.warning("Failed to restore localStorage: %s", e)

    # 3. Optionally restore open pages
    pages_opened = 0
    if restore_pages:
        for url in session.get("pages", []):
            if url and url != "about:blank" and url != session.get("current_url", ""):
                try:
                    await browser.get(url, new_tab=True)
                    pages_opened += 1
                except Exception:
                    pass

    # 4. Reload current page to apply cookies
    try:
        await tab.reload()
        await tab
    except Exception:
        pass

    saved_count = len(session.get("cookies", []))
    cookie_line = f"  Cookies restored: {cookies_restored} of {saved_count} saved"
    if cookies_restored < saved_count:
        cookie_line += (
            f"\n  Note: {saved_count - cookies_restored} cookie(s) did not survive"
            " — expired tokens and cookies for other origins are dropped by Chrome."
        )
        if cookie_error:
            cookie_line += f"\n  Error: {cookie_error}"
    return (
        f"Session '{session.get('name', '')}' loaded from {filepath}\n"
        f"{cookie_line}\n"
        f"  localStorage items restored: {ls_restored}\n"
        f"  Pages re-opened: {pages_opened}"
    )


@tool(title="List sessions", read_only=True)
async def list_sessions() -> str:
    """List saved session files with their name, save time and contents.

    Shows the filename to hand to load_session, along with how many cookies and
    localStorage entries each one holds, newest first.

    Sessions live in ~/.nodriver-mcp/sessions/ and are never cleaned up
    automatically, so old logins accumulate there over time.
    """
    _ensure_sessions_dir()

    # Sort by modification time, not by name. Filenames carry a timestamp but
    # they start with the session's *name*, so reverse-alphabetical order put
    # "toolcheck" from yesterday above "livecheck" from today — and an agent
    # told "newest first" reasonably takes the top entry, which then loads a
    # stale login.
    def _saved_at(fname: str) -> float:
        try:
            return os.path.getmtime(os.path.join(_SESSIONS_DIR, fname))
        except OSError:
            return 0.0

    files = sorted(
        [f for f in os.listdir(_SESSIONS_DIR) if f.endswith(".json")],
        key=_saved_at,
        reverse=True,
    )

    if not files:
        return "No saved sessions found."

    lines = [f"Saved sessions ({len(files)}):"]
    for f in files:
        try:
            filepath = os.path.join(_SESSIONS_DIR, f)
            with open(filepath, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            name = data.get("name", "unknown")
            saved_at = data.get("saved_at", "unknown")
            n_cookies = len(data.get("cookies", []))
            n_ls = len(data.get("localStorage", {}))
            lines.append(f"  {f}")
            lines.append(f"    Name: {name} | Saved: {saved_at} | Cookies: {n_cookies} | localStorage: {n_ls}")
        except Exception:
            lines.append(f"  {f} (unable to read)")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Content extraction, waiting, export, cookies, runtime flags
# ---------------------------------------------------------------------------

@tool(title="Get page content", read_only=True)
async def get_page_content(
    format: Annotated[
        Literal["text", "html"],
        Field(description=(
            '"text" returns document.body.innerText — visible text without markup, '
            'which is what you want for reading. "html" returns the full outerHTML '
            "including scripts and attributes, needed when you care about markup, "
            "data- attributes or hidden field values."
        )),
    ] = "text",
    max_chars: Annotated[
        int,
        Field(ge=0, description=(
            "Truncate the output at this many characters. 0 means no limit, which is "
            'risky on large pages — especially with format="html".'
        )),
    ] = 100000,
    file_path: Annotated[
        str,
        Field(description=(
            "Write the content to this local path instead of returning it — the way "
            "to capture a large page without flooding the conversation."
        )),
    ] = "",
    frame: Annotated[
        str,
        Field(description=(
            "Read inside one of the page's frames instead of the main document: an "
            "index or frame id from list_frames. Chrome's DOM queries never cross a "
            "frame boundary, so anything inside an iframe is unreachable without "
            "this. The frame is read through an isolated world, which shares the DOM "
            "but not the page's own JavaScript variables. Empty string reads the main "
            "document."
        )),
    ] = "",
) -> str:
    """Get the page's visible text, or its full HTML.

    The cheapest way to read a page when you only need content and not the uids
    take_snapshot provides: no accessibility tree is built, and the text form
    carries no markup overhead.

    Returns the DOM as it stands right now, so on pages that render
    asynchronously call wait_for or wait_for_selector first.

    Use take_snapshot when you intend to interact with elements, and
    query_selector when you want specific elements rather than the whole page.
    """
    tab = await _active_tab()
    if format == "html":
        content = await _evaluate_value(tab, "document.documentElement.outerHTML", frame=frame)
    else:
        # A <frameset> page has no body, and document.body.innerText would be ''
        # — indistinguishable from a blank page. Fall back to documentElement and
        # say so when the text is empty but frames are present.
        content = await _evaluate_value(
            tab, "(document.body || document.documentElement || {}).innerText || ''",
            frame=frame,
        )
    content = content or ""
    if format == "text" and not content.strip():
        try:
            frames = await _evaluate_value(
                tab, "document.querySelectorAll('frame,iframe').length", frame=frame
            )
        except Exception:
            frames = 0
        if frames:
            return (
                f"(no text in the main document; this page is built from {frames} frame(s), "
                "whose content is not included)"
            )
    if file_path:
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"Saved {len(content)} chars of {format} to {file_path}."
    if max_chars and len(content) > max_chars:
        return content[:max_chars] + f"\n... (truncated, {len(content)} chars total)"
    return content


@tool(title="Query CSS selector", read_only=True)
async def query_selector(
    selector: Annotated[
        str,
        Field(description=(
            'A CSS selector, e.g. "a.result", "#nav li", "input[type=file]". Standard '
            "querySelectorAll syntax — no jQuery extensions such as :contains()."
        )),
    ],
    limit: Annotated[
        int, Field(gt=0, description="Maximum number of matching elements to return.")
    ] = 20,
    frame: Annotated[
        str,
        Field(description=(
            "Read inside one of the page's frames instead of the main document: an "
            "index or frame id from list_frames. Chrome's DOM queries never cross a "
            "frame boundary, so anything inside an iframe is unreachable without "
            "this. The frame is read through an isolated world, which shares the DOM "
            "but not the page's own JavaScript variables. Empty string reads the main "
            "document."
        )),
    ] = "",
) -> str:
    """Find elements by CSS selector; list their tag, text, href, id and class.

    The efficient way to pull a repeated structure off a page — search results,
    product tiles, table rows — without paying for a full snapshot.

    Returns a compact listing only. It yields no uids, so it cannot drive clicks:
    take a snapshot when you need to interact, or operate on the elements
    directly via evaluate_script.

    Element text is truncated to 200 characters.
    """
    tab = await _active_tab()
    sel = json.dumps(selector)
    expr = (
        "JSON.stringify([...document.querySelectorAll(%s)].slice(0,%d).map(el=>({"
        "tag:el.tagName.toLowerCase(),"
        "text:(el.innerText||el.textContent||'').trim().slice(0,200),"
        "href:el.getAttribute('href')||null,"
        "id:el.id||null,"
        "cls:(typeof el.className==='string'&&el.className)||null"
        "})))" % (sel, int(limit))
    )
    try:
        raw = await _evaluate_value(tab, expr, frame=frame)
        items = json.loads(raw) if raw else []
    except Exception as e:
        raise ToolFailure(f"Querying '{selector}': {e}")
    if not items:
        return f"No elements match '{selector}'."
    lines = [f"{len(items)} element(s) for '{selector}':"]
    for i, el in enumerate(items):
        parts = [el.get("tag", "?")]
        if el.get("id"):
            parts.append(f"#{el['id']}")
        if el.get("href"):
            parts.append(f"href={el['href']}")
        line = f"  [{i}] " + " ".join(parts)
        if el.get("text"):
            line += f' — "{el["text"]}"'
        lines.append(line)
    return "\n".join(lines)


@tool(title="Get computed styles", read_only=True)
async def get_computed_styles(
    selector: Annotated[
        str,
        Field(description=(
            'CSS selector of the element to inspect, e.g. "#header" or ".btn.primary". '
            "The first match is used. Leave empty to use `uid` instead."
        )),
    ] = "",
    uid: Annotated[
        str,
        Field(description=(
            "Element uid from find_elements or take_snapshot, as an alternative to "
            "`selector`. Ignored when `selector` is given."
        )),
    ] = "",
    properties: Annotated[
        list[str] | None,
        Field(description=(
            'Only return these CSS properties, e.g. ["display", "color", "font-size"]. '
            "Omit to get the properties that differ from the browser default, which is "
            "usually what you want — the full computed set is several hundred entries."
        )),
    ] = None,
) -> str:
    """Read an element's computed styles, as the browser actually resolved them.

    Computed styles are the end result of the whole cascade, so this answers
    what a stylesheet alone cannot: why an element is invisible
    (`display: none`, `visibility: hidden`, `opacity: 0`), what a CSS variable
    resolved to, or which font actually got used.

    Also reports the element's box: position, size, and whether it is currently
    in the viewport. An element with zero width or height is present in the DOM
    but not rendered, which is the usual reason a click appears to do nothing.

    By default only properties that differ from the browser default are
    returned, because the full set runs to several hundred entries and buries
    the interesting ones.
    """
    tab = await _active_tab()

    if not selector and not uid:
        raise ToolFailure("Provide either selector or uid.")

    if selector:
        sel = json.dumps(selector)
        expr = f"document.querySelector({sel})"
    else:
        if uid not in _uid_to_element:
            raise ToolFailure(f"Unknown uid '{uid}'. Take a new snapshot first.")
        try:
            remote_obj = await _resolve_uid(tab, uid)
        except ValueError as e:
            raise ToolFailure(f"{e}")
        expr = None

    wanted = json.dumps([p.strip() for p in (properties or []) if p and p.strip()])
    body = (
        "function() {"
        " const el = this;"
        " if (!el) return null;"
        f" const want = {wanted};"
        " const cs = getComputedStyle(el);"
        " const out = {};"
        " if (want.length) {"
        "   for (const p of want) out[p] = cs.getPropertyValue(p);"
        " } else {"
        "   const probe = document.createElement(el.tagName);"
        "   document.body.appendChild(probe);"
        "   const base = getComputedStyle(probe);"
        "   for (const p of cs) { const v = cs.getPropertyValue(p);"
        "     if (v !== base.getPropertyValue(p)) out[p] = v; }"
        "   probe.remove();"
        " }"
        " const r = el.getBoundingClientRect();"
        # Hand back a JSON string, not an object: CDP returns objects in a typed
        # wire form that differs between the two call paths below, and decoding
        # that twice is how this went wrong the first time.
        " return JSON.stringify({tag: el.tagName.toLowerCase(), styles: out,"
        "   box: {x: Math.round(r.x), y: Math.round(r.y),"
        "     width: Math.round(r.width), height: Math.round(r.height)},"
        "   rendered: r.width > 0 && r.height > 0,"
        "   inViewport: r.top < innerHeight && r.bottom > 0 && r.left < innerWidth && r.right > 0}); }"
    )

    try:
        if expr is not None:
            raw = await _evaluate_value(tab, f"({body}).call({expr})")
        else:
            remote = await _call_function_on(
                tab,
                function_declaration=body,
                object_id=remote_obj.object_id,
                return_by_value=True,
            )
            raw = remote.value if remote else None
    except Exception as e:
        raise ToolFailure(f"Reading computed styles: {e}")

    if not raw:
        return f"No element matches '{selector or uid}'."
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as e:
        raise ToolFailure(f"Decoding computed styles: {e}")
    if not isinstance(data, dict):
        return f"No element matches '{selector or uid}'."

    styles = data.get("styles") or {}
    box = data.get("box") or {}
    lines = [
        f"<{data.get('tag')}> {selector or f'uid={uid}'}",
        f"  box: {box.get('width')}x{box.get('height')} at ({box.get('x')}, {box.get('y')})",
        f"  rendered: {data.get('rendered')} | in viewport: {data.get('inViewport')}",
        f"  computed styles ({len(styles)}):",
    ]
    for k in sorted(styles):
        lines.append(f"    {k}: {styles[k]}")
    return "\n".join(lines)


@tool(title="Scroll to element", open_world=True)
async def scroll_to_selector(
    selector: Annotated[
        str,
        Field(description="CSS selector of the element to scroll to; the first match wins."),
    ],
) -> str:
    """Scroll the first element matching a CSS selector into view, centered.

    More precise than scroll_page when you already know what you are looking
    for, and the usual preparation for click_at, which needs its target inside
    the viewport.

    `click` scrolls to its own target, so this is unnecessary before it. Reports
    whether anything matched instead of failing silently.
    """
    tab = await _active_tab()
    sel = json.dumps(selector)
    expr = (
        "(() => { const el=document.querySelector(%s); if(!el) return false; "
        "el.scrollIntoView({block:'center', inline:'center'}); return true; })()" % sel
    )
    try:
        ok = await _evaluate_value(tab, expr)
    except Exception as e:
        # Only call it a bad selector when it is one; a detached context or a
        # crashed renderer arrives here too and deserves its own words.
        if "SyntaxError" in str(e) or "not a valid selector" in str(e):
            raise ToolFailure(f"Invalid selector '{selector}': {e}")
        raise ToolFailure(f"Scrolling to '{selector}': {e}")
    return f"Scrolled to '{selector}'." if ok else f"No element matches '{selector}'."


# Blocking is matched on the resource type Chrome reports for each request, not
# on how the URL happens to be spelled. The previous implementation built glob
# patterns from file extensions ("*.ico*", "*.css*") and handed them to
# Network.setBlockedURLs, which got both halves wrong on any site that serves
# assets from an extension-less endpoint. Measured on en.wikipedia.org, whose
# /w/load.php serves CSS, JS and icons from one path: blocking "image" also
# killed the stylesheets and scripts, because "*.ico*" matches the substring
# ".ico" inside "modules=skins.vector.icons" — while blocking "stylesheet"
# blocked nothing at all, because that URL contains no ".css" anywhere.
_RESOURCE_TYPE_NAMES: dict[str, str] = {
    "image": "Image",
    "font": "Font",
    "stylesheet": "Stylesheet",
    "media": "Media",
}

# One interception handler per target, so re-calling the tool replaces rather
# than stacks them.
_resource_block_handlers: dict[str, Any] = {}


@tool(title="Block resource types", idempotent=True)
async def block_resources(
    types: Annotated[
        list[Literal["image", "font", "stylesheet", "media"]] | None,
        Field(description=(
            'Resource types to block. ["image", "font", "media"] is the usual choice '
            "for scraping — it keeps stylesheets, so layout-dependent behaviour still "
            "works. Pass an empty list or omit to unblock everything."
        )),
    ] = None,
) -> str:
    """Block images, fonts, stylesheets or media to speed up page loads.

    Removes most of the bytes on a media-heavy page, which makes scraping
    several times faster and far cheaper over a metered or proxied connection.

    Blocking stylesheets breaks layout, so anything that depends on element
    geometry becomes unreliable — click_at, element screenshots, and the
    `visible` check in wait_for_selector. Text extraction is unaffected.

    Requests are matched on the resource type Chrome reports for them, so an
    asset served from an extension-less URL is still blocked, and blocking one
    type never catches another.

    Applies to ONE TAB — the selected page — and stays in effect there across
    navigations until called again with no types. A tab opened afterwards with
    new_page starts unblocked and needs its own call.
    """
    tab = await _active_tab()
    import nodriver.cdp.fetch as cdp_fetch
    import nodriver.cdp.network as cdp_net

    types = types or []
    valid, unknown = [], []
    for t in types:
        key = (t or "").strip().lower()
        if key in _RESOURCE_TYPE_NAMES:
            valid.append(key)
        elif key:
            unknown.append(t)

    target = _target_key(tab)
    previous = _resource_block_handlers.pop(target, None)
    if previous is not None:
        try:
            tab.remove_handler(cdp_fetch.RequestPaused, previous)
        except Exception:
            pass

    if not valid:
        try:
            await tab.send(cdp_fetch.disable())
        except Exception:
            pass
        base = "Resource blocking disabled (all resources allowed)."
    else:
        wanted = sorted(set(valid))

        async def _on_paused(event: cdp_fetch.RequestPaused) -> None:
            # Only the blocked types are intercepted, so anything that arrives
            # here is meant to fail. Continue on error rather than leaving the
            # request hanging, which would stall the page load.
            try:
                await tab.send(cdp_fetch.fail_request(
                    request_id=event.request_id,
                    error_reason=cdp_net.ErrorReason.BLOCKED_BY_CLIENT,
                ))
            except Exception:
                try:
                    await tab.send(cdp_fetch.continue_request(request_id=event.request_id))
                except Exception:
                    pass

        await tab.send(cdp_fetch.enable(patterns=[
            cdp_fetch.RequestPattern(
                url_pattern="*",
                resource_type=cdp_net.ResourceType(_RESOURCE_TYPE_NAMES[v]),
                request_stage=cdp_fetch.RequestStage.REQUEST,
            )
            for v in wanted
        ]))
        tab.add_handler(cdp_fetch.RequestPaused, _on_paused)
        _resource_block_handlers[target] = _on_paused
        base = f"Blocking resource types: {', '.join(wanted)}."
    if unknown:
        base += f" Ignored unknown: {', '.join(unknown)} (valid: image, font, stylesheet, media)."
    return base


# ---------------------------------------------------------------------------
# Response-body capture
# ---------------------------------------------------------------------------
# get_network_request asks Chrome for a body only once someone asks, and by then
# it is often gone. Measured on Chrome 151: a 12 MB response was already
# "evicted from inspector cache" at its own loadingFinished, and a small JSON
# response that read fine a moment earlier answered "No resource with given
# identifier found" after one cross-site navigation. A body taken while the
# response is still paused cannot be lost that way.
#
# Why a CDP connection of its own instead of the tab's sessions:
#   * Fetch.enable replaces the Fetch configuration of its session, and
#     block_resources and proxy authentication already use Fetch on the tab's.
#     A separate session intercepts independently; Chrome chains the two.
#   * Coverage, measured with a page fetch, a dedicated worker, a blob worker, a
#     request a service worker passes through and one it makes itself: Network
#     on the page saw 2 of 5, Fetch on the page 3 (not the service worker's),
#     Fetch on the browser target only the 2 workers. Fetch on the page plus
#     Fetch on the service worker's own target saw all 5 — and browser-level
#     auto-attach is what reaches both, including tabs the page opens itself.
#   * waitForDebuggerOnStart holds every new target until interception is
#     armed, so the first request of a new tab or a freshly started service
#     worker is not missed.

_CAPTURE_ROOT = os.path.join(_STATE_DIR, "captures")

# Responses that never really end. Fetch.getResponseBody waits for the end, so
# the page would receive nothing until then — an EventSource never. These are
# released at once and written chunk by chunk as they arrive instead.
_STREAMING_MIME_TYPES = frozenset({"text/event-stream", "application/x-ndjson"})

_CAPTURE_EXTENSIONS: dict[str, str] = {
    "application/json": ".json", "text/html": ".html", "text/css": ".css",
    "text/javascript": ".js", "application/javascript": ".js",
    "text/plain": ".txt", "text/event-stream": ".txt", "application/x-ndjson": ".ndjson",
    "text/xml": ".xml", "application/xml": ".xml", "application/pdf": ".pdf",
    "application/wasm": ".wasm", "image/png": ".png", "image/jpeg": ".jpg",
    "image/gif": ".gif", "image/webp": ".webp", "image/avif": ".avif",
    "image/svg+xml": ".svg", "image/x-icon": ".ico", "font/woff": ".woff",
    "font/woff2": ".woff2", "video/mp4": ".mp4", "audio/mpeg": ".mp3",
}


def _capture_filename(seq: int, url: str, mime: str) -> str:
    """A name that says where the body came from: 0007_api.example.com_search.json"""
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    host = parts.hostname or parts.scheme or "local"
    stem, url_ext = os.path.splitext(parts.path.rstrip("/").rsplit("/", 1)[-1])
    ext = _CAPTURE_EXTENSIONS.get(mime)
    if ext is None and mime.endswith("+json"):
        ext = ".json"
    if ext is None and re.fullmatch(r"\.[A-Za-z0-9]{1,6}", url_ext):
        ext = url_ext.lower()
    if ext is None:
        ext = ".txt" if mime.startswith("text/") else ".bin"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{host}_{stem or 'index'}").strip("_.")
    return f"{seq:04d}_{slug[:80]}{ext}"


def _write_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


def _link_captured_body(target: str, network_id: str | None, path: str) -> None:
    """Tell the network log where a request's body went, so the lazy lookup
    (get_network_request) can fall back to it once Chrome has dropped its copy."""
    if not target or not network_id:
        return
    for batch in (_network_requests, *reversed(_preserved_network_requests)):
        for rec in reversed(batch):
            if rec.get("target") == target and rec.get("id") == network_id and rec.get("redirect_to") is None:
                rec["captured_file"] = path
                return


class _BodyCapture:
    """One running capture: a CDP connection of its own, and what it saved.

    Speaks raw CDP over its own websocket rather than through a nodriver
    Connection, because it has to know which session every event came from, and
    nodriver's dispatcher drops the sessionId.
    """

    def __init__(
        self,
        ws_url: str,
        pattern: str,
        types: list[str],
        out_dir: str,
        max_bytes: int,
    ) -> None:
        self.ws_url = ws_url
        self.pattern = pattern
        self.types = types
        self.out_dir = out_dir
        self.manifest = os.path.join(out_dir, "capture.jsonl")
        self.max_bytes = max_bytes
        self.started = time.time()
        self.ws: Any = None
        self.reader: asyncio.Task | None = None
        self.msg_id = 0
        self.replies: dict[int, asyncio.Future] = {}
        self.sessions: dict[str, dict] = {}  # sessionId -> {"type", "url"}
        self.arm_errors: list[str] = []
        self.seq = 0
        self.recent: list[dict] = []  # newest last, capped
        self.saved = 0
        self.saved_bytes = 0
        self.skipped: dict[str, int] = {}
        self.failed = 0
        self.failures: list[str] = []
        # (sessionId, network requestId) -> an event stream being written.
        self.streams: dict[tuple[str, str], dict] = {}
        self.tasks: set[asyncio.Task] = set()
        self.ended: str | None = None  # why it stopped, once it has

    # -- transport -------------------------------------------------------------

    async def open(self) -> None:
        import websockets

        # No keepalive pings: a multi-megabyte body can hold the loop long enough
        # to miss one, and a dropped capture connection is exactly the silent
        # loss this exists to prevent. nodriver sets the same size ceiling.
        self.ws = await websockets.connect(self.ws_url, max_size=2**28, ping_interval=None)
        self.reader = asyncio.create_task(self._read())

    async def send(
        self,
        method: str,
        params: dict | None = None,
        session: str | None = None,
        timeout: float | None = 30,
    ) -> dict:
        self.msg_id += 1
        mid = self.msg_id
        message: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        future = asyncio.get_running_loop().create_future()
        self.replies[mid] = future
        try:
            await self.ws.send(json.dumps(message))
            return await asyncio.wait_for(future, timeout)
        finally:
            self.replies.pop(mid, None)

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                message = json.loads(raw)
                if "id" in message:
                    future = self.replies.get(message["id"])
                    if future is None or future.done():
                        continue
                    if "error" in message:
                        future.set_exception(RuntimeError(message["error"].get("message", "CDP error")))
                    else:
                        future.set_result(message.get("result") or {})
                else:
                    self._dispatch(
                        message.get("method", ""), message.get("params") or {}, message.get("sessionId", "")
                    )
        except Exception:
            pass
        finally:
            if self.ended is None:
                self.ended = "the connection to the browser closed (was the browser closed?)"
            for future in self.replies.values():
                if not future.done():
                    future.set_exception(ConnectionError("capture connection closed"))

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def _dispatch(self, method: str, params: dict, session: str) -> None:
        if method == "Fetch.requestPaused":
            self._spawn(self._on_paused(params, session))
        elif method == "Target.attachedToTarget":
            self._spawn(self._on_attached(params))
        elif method == "Target.detachedFromTarget":
            self.sessions.pop(params.get("sessionId", ""), None)
        elif method.startswith("Network.") and self.streams:
            key = (session, params.get("requestId", ""))
            if key not in self.streams:
                return
            if method == "Network.dataReceived":
                # Handled inline, not as a task: chunks must land in arrival order.
                self._on_stream_data(key, params)
            elif method == "Network.responseReceived":
                self._spawn(self._start_stream(key, session))
            elif method == "Network.loadingFinished":
                self._end_stream(key, "complete")
            elif method == "Network.loadingFailed":
                self._end_stream(
                    key,
                    "stream closed by the page" if params.get("canceled")
                    else f"stream broke off: {params.get('errorText') or 'error'}",
                )

    # -- arming ------------------------------------------------------------------

    def _patterns(self) -> list[dict]:
        base = {"urlPattern": self.pattern, "requestStage": "Response"}
        if not self.types:
            return [base]
        return [{**base, "resourceType": t} for t in self.types]

    async def start(self) -> None:
        await self.open()
        await self.send("Target.setAutoAttach", {
            "autoAttach": True,
            "waitForDebuggerOnStart": True,
            "flatten": True,
            # Pages and the workers that are targets of their own. Dedicated
            # workers are not listed: the page's Fetch session already sees
            # their requests (measured), and they are not top-level targets.
            "filter": [
                {"type": "page"}, {"type": "service_worker"}, {"type": "shared_worker"},
                {"exclude": True},
            ],
        })

    async def _on_attached(self, params: dict) -> None:
        session = params.get("sessionId", "")
        info = params.get("targetInfo") or {}
        kind = info.get("type", "")
        # Registered before arming: a request can be paused the instant Fetch is
        # on, and its handler needs to know what kind of target it came from.
        self.sessions[session] = {
            "target_id": info.get("targetId", ""), "type": kind, "url": info.get("url", ""), "armed": False
        }
        try:
            await self.send("Fetch.enable", {"patterns": self._patterns()}, session)
            if kind == "page":
                # Only for event streams, which are read through Network. It has to
                # be on before their request starts, or Chrome keeps no record of
                # it to stream from.
                await self.send("Network.enable", {
                    "maxTotalBufferSize": 10_000_000,
                    "maxResourceBufferSize": 5_000_000,
                }, session)
            self.sessions[session]["armed"] = True
        except Exception as e:  # noqa: BLE001
            self.sessions.pop(session, None)
            self.arm_errors.append(f"{kind} {info.get('url', '')[:80]}: {e}")
        finally:
            if params.get("waitingForDebugger"):
                try:
                    await self.send("Runtime.runIfWaitingForDebugger", {}, session)
                except Exception:
                    pass

    # -- bodies ------------------------------------------------------------------

    async def _on_paused(self, params: dict, session: str) -> None:
        try:
            await self._take_body(params, session)
        except Exception as e:  # noqa: BLE001
            self._fail((params.get("request") or {}).get("url", ""), str(e))
        finally:
            # Always let the response go on to the page, whatever happened here.
            try:
                await self.send("Fetch.continueRequest", {"requestId": params["requestId"]}, session)
            except Exception:
                pass

    async def _take_body(self, params: dict, session: str) -> None:
        request = params.get("request") or {}
        status = params.get("responseStatusCode")
        if params.get("responseErrorReason") or status is None:
            self._skip("failed before a response arrived")
            return
        headers = {h["name"].lower(): h["value"] for h in params.get("responseHeaders") or []}
        if 300 <= status < 400 and "location" in headers:
            self._skip("redirect (no body)")
            return
        if status == 304:
            self._skip("304: body came from Chrome's cache")
            return
        if status == 204 or request.get("method") == "HEAD":
            self._skip("no body (204 or HEAD)")
            return
        mime = headers.get("content-type", "").split(";")[0].strip().lower()
        entry = self._entry(params, session, status, mime, headers)

        if mime in _STREAMING_MIME_TYPES:
            network_id = params.get("networkId")
            if self.sessions.get(session, {}).get("type") == "page" and network_id:
                self.streams[(session, network_id)] = {"entry": entry, "state": "released", "chunks": []}
            else:
                self._skip("event stream outside a page (not readable there)")
            return

        length = headers.get("content-length", "")
        if length.isdigit() and int(length) > self.max_bytes:
            self._skip("larger than max_body_mb")
            return

        body = await self.send(
            "Fetch.getResponseBody", {"requestId": params["requestId"]}, session, timeout=None
        )
        if body.get("base64Encoded"):
            data = base64.b64decode(body.get("body") or "")
        else:
            data = (body.get("body") or "").encode("utf-8")
        path = self._path_for(entry)
        await asyncio.to_thread(_write_bytes, path, data)
        self._finish(entry, path, len(data), "complete")

    def _entry(self, params: dict, session: str, status: int, mime: str, headers: dict) -> dict:
        self.seq += 1
        request = params.get("request") or {}
        entry: dict[str, Any] = {
            "seq": self.seq,
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "url": request.get("url", ""),
            "method": request.get("method", ""),
            "status": status,
            "mime_type": mime,
            "resource_type": params.get("resourceType", ""),
            "source": self.sessions.get(session, {}).get("type", ""),
            "target_id": self.sessions.get(session, {}).get("target_id", ""),
            "network_id": params.get("networkId"),
        }
        if request.get("postData"):
            entry["post_data"] = request["postData"]
        elif request.get("hasPostData"):
            entry["post_data"] = None  # sent, but too large for Chrome to include
        entry["response_headers"] = headers
        return entry

    def _path_for(self, entry: dict) -> str:
        name = _capture_filename(entry["seq"], entry["url"], entry["mime_type"])
        path = os.path.join(self.out_dir, name)
        stem, ext = os.path.splitext(path)
        n = 1
        while os.path.exists(path):  # never overwrite an earlier capture's file
            path = f"{stem}-{n}{ext}"
            n += 1
        return path

    def _finish(self, entry: dict, path: str, size: int, outcome: str) -> None:
        entry["file"] = os.path.basename(path)
        entry["bytes"] = size
        entry["outcome"] = outcome
        try:
            with open(self.manifest, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as e:
            self._fail(entry["url"], f"manifest not written: {e}")
        self.saved += 1
        self.saved_bytes += size
        self.recent.append(entry)
        if len(self.recent) > 200:
            self.recent.pop(0)
        _link_captured_body(entry["target_id"], entry.get("network_id"), path)

    def _skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def _fail(self, url: str, reason: str) -> None:
        self.failed += 1
        if len(self.failures) < 20:
            self.failures.append(f"{url[:120]} — {reason}")

    # -- event streams -------------------------------------------------------------

    async def _start_stream(self, key: tuple[str, str], session: str) -> None:
        stream = self.streams.get(key)
        if stream is None or stream["state"] != "released":
            return
        stream["state"] = "starting"
        try:
            reply = await self.send("Network.streamResourceContent", {"requestId": key[1]}, session)
            buffered = base64.b64decode(reply.get("bufferedData") or "")
        except Exception as e:  # noqa: BLE001
            # Chrome refuses once the response has finished; then the whole body
            # is in its buffer and can be read the ordinary way.
            self.streams.pop(key, None)
            try:
                body = await self.send("Network.getResponseBody", {"requestId": key[1]}, session)
                data = (
                    base64.b64decode(body.get("body") or "") if body.get("base64Encoded")
                    else (body.get("body") or "").encode("utf-8")
                )
                path = self._path_for(stream["entry"])
                await asyncio.to_thread(_write_bytes, path, data)
                self._finish(stream["entry"], path, len(data), "complete")
            except Exception:  # noqa: BLE001
                self._fail(stream["entry"]["url"], f"event stream not readable: {e}")
            return
        path = self._path_for(stream["entry"])
        handle = open(path, "wb")
        written = 0
        for chunk in (buffered, *stream["chunks"]):
            handle.write(chunk)
            written += len(chunk)
        handle.flush()
        stream.update(state="streaming", path=path, handle=handle, bytes=written, chunks=[])
        if stream.get("end"):
            self._end_stream(key, stream["end"])

    def _on_stream_data(self, key: tuple[str, str], params: dict) -> None:
        stream = self.streams[key]
        if not params.get("data"):
            return
        chunk = base64.b64decode(params["data"])
        if stream["state"] == "streaming":
            stream["handle"].write(chunk)
            stream["handle"].flush()  # readable on disk while the stream is still open
            stream["bytes"] += len(chunk)
        else:
            stream["chunks"].append(chunk)

    def _end_stream(self, key: tuple[str, str], outcome: str) -> None:
        stream = self.streams.get(key)
        if stream is None:
            return
        if stream["state"] == "starting":
            stream["end"] = outcome  # _start_stream finishes it
            return
        self.streams.pop(key, None)
        if stream["state"] == "released":
            self._fail(stream["entry"]["url"], f"{outcome} before any of it arrived")
            return
        stream["handle"].close()
        self._finish(stream["entry"], stream["path"], stream["bytes"], outcome)

    # -- lifecycle -------------------------------------------------------------------

    async def stop(self, reason: str) -> None:
        if self.ended is None:
            self.ended = reason
        # Bodies already being read get a moment to land on disk.
        if self.tasks:
            await asyncio.wait(set(self.tasks), timeout=3)
        try:
            # Turning auto-attach off detaches every session it made, which ends
            # their interception; Chrome releases anything still paused.
            await self.send("Target.setAutoAttach", {"autoAttach": False, "waitForDebuggerOnStart": False}, timeout=5)
        except Exception:
            pass
        for key in list(self.streams):
            if self.streams[key]["state"] == "streaming":
                self._end_stream(key, "still streaming when the capture stopped")
            else:
                self.streams.pop(key, None)
        for task in list(self.tasks):
            task.cancel()
        try:
            await asyncio.wait_for(self.ws.close(), timeout=5)
        except Exception:
            pass
        if self.reader is not None:
            self.reader.cancel()

    def summary(self) -> str:
        types = ", ".join(self.types) if self.types else "all types"
        kinds: dict[str, int] = {}
        for s in self.sessions.values():
            if s["armed"]:
                kinds[s["type"]] = kinds.get(s["type"], 0) + 1
        armed = ", ".join(f"{n} {k.replace('_', ' ')}{'s' if n != 1 else ''}" for k, n in sorted(kinds.items()))
        lines = [
            f'Pattern "{self.pattern}" ({types}) -> {self.out_dir}',
            f"{'Running' if self.ended is None else 'Ran'} {time.time() - self.started:.0f}s"
            + (f", intercepting on {armed}." if armed and self.ended is None else "."),
            f"Saved {self.saved} bod{'y' if self.saved == 1 else 'ies'} "
            f"({self.saved_bytes / 1_048_576:.2f} MB)"
            + (f"; {len(self.streams)} event stream(s) still open." if self.streams else "."),
        ]
        if self.skipped:
            lines.append("Skipped: " + ", ".join(f"{r} ({n})" for r, n in sorted(self.skipped.items())) + ".")
        if self.failed:
            lines.append(f"Failed {self.failed}:")
            lines += [f"  {f}" for f in self.failures]
        if self.arm_errors:
            lines.append("Could not intercept on:")
            lines += [f"  {e}" for e in self.arm_errors[:10]]
        if self.saved:
            lines.append(f"Index of every file: {self.manifest}")
            lines.append("Latest:")
            for e in self.recent[-10:]:
                done = "" if e["outcome"] == "complete" else f" [{e['outcome']}]"
                lines.append(
                    f"  {e['file']}  {e['status']} {e['mime_type'] or '?'} {e['bytes']}B{done}  {e['url'][:100]}"
                )
        return "\n".join(lines)


_body_capture: _BodyCapture | None = None
_last_capture_summary: str = ""
# Set when a capture ended without the agent being told — the browser closed
# under it — so the next stop reports that instead of "nothing is running".
_last_capture_unseen: bool = False
_last_capture_dir: str = ""  # where the most recent capture wrote, for search_bodies


async def _end_body_capture(reason: str) -> str:
    """Stop the running capture, if any, and return its final summary."""
    global _body_capture, _last_capture_summary, _last_capture_unseen
    capture = _body_capture
    if capture is None:
        return ""
    _body_capture = None
    try:
        await capture.stop(reason)
    except Exception:
        logger.warning("stopping the body capture failed", exc_info=True)
    _last_capture_summary = f"Ended: {capture.ended}.\n{capture.summary()}"
    _last_capture_unseen = True
    return _last_capture_summary


@tool(title="Capture response bodies to disk")
async def capture_bodies(
    action: Annotated[
        Literal["start", "status", "stop"],
        Field(description=(
            '"start" begins capturing in the background, "status" reports progress '
            'while it runs, "stop" ends it and reports what was saved.'
        )),
    ] = "start",
    url_pattern: Annotated[
        str,
        Field(description=(
            'Which responses to keep, matched against the full URL — required for '
            'start. "*" matches any run of characters and "?" exactly one, as in '
            'Chrome\'s own interception patterns: "*/api/*", "*graphql*". A pattern '
            'without "*" matches anywhere in the URL. "*" keeps everything.'
        )),
    ] = "",
    out_dir: Annotated[
        str,
        Field(description=(
            "Folder to write into, created if missing. Empty uses "
            "~/.nodriver-mcp/captures/<timestamp>."
        )),
    ] = "",
    resource_types: Annotated[
        list[ResourceTypeName] | None,
        Field(description=(
            'Only these resource types, e.g. ["XHR", "Fetch"] for a page\'s own API '
            "calls. Omit for all."
        )),
    ] = None,
    max_body_mb: Annotated[
        int,
        Field(ge=1, le=150, description=(
            "Skip a response whose Content-Length announces more than this many MB. "
            "A captured body is held in memory whole on its way to disk."
        )),
    ] = 100,
) -> str:
    """Save every matching response body to disk the moment it arrives, in the background.

    get_network_request asks Chrome for a body only when you ask — by then it is
    often gone: Chrome drops bodies over ~10 MB at once, and a navigation to
    another site drops the rest. This takes each body while the response is
    still paused, before the page even sees it, and writes it to a file.

    Covers the whole browser until stopped: every tab, including ones the page
    opens itself, plus dedicated workers and service workers. Each body is its
    own file; capture.jsonl beside them records URL, method, POST data, status
    and headers per file. list_network_requests marks captured requests "saved",
    and get_network_request falls back to the file.

    Not captured: responses from Chrome's cache (they never touch the network —
    reload with ignore_cache), redirects, and event streams inside workers.
    Event streams on a page are written as they arrive; every other matching
    response reaches the page only once complete, so keep the pattern off
    long-running downloads.
    """
    global _body_capture, _last_capture_unseen, _last_capture_dir
    if _body_capture is not None and _body_capture.ended is not None:
        # Its connection died under it: the browser crashed or was closed from
        # outside. Say so, rather than report a capture that is not running.
        await _end_body_capture(_body_capture.ended)
    if action == "status":
        if _body_capture is not None:
            return f"Capture running.\n{_body_capture.summary()}"
        if _last_capture_summary:
            _last_capture_unseen = False
            return f"No capture running. The last one:\n{_last_capture_summary}"
        return "No capture running."
    if action == "stop":
        if _body_capture is None:
            if _last_capture_unseen:
                _last_capture_unseen = False
                return f"No capture was running any more; it had already ended.\n{_last_capture_summary}"
            raise ToolFailure("No capture is running.")
        summary = await _end_body_capture("stopped by request")
        _last_capture_unseen = False
        return "Capture stopped. " + summary

    pattern = url_pattern.strip()
    if not pattern:
        raise ToolFailure('url_pattern is required to start a capture; pass "*" for everything.')
    note = ""
    if "*" not in pattern:
        pattern = f"*{pattern}*"
        note = f' (no "*" in the pattern, so it matches anywhere in the URL: "{pattern}")'
    if _body_capture is not None:
        raise ToolFailure("A capture is already running — stop it first.\n" + _body_capture.summary())

    directory = os.path.abspath(os.path.expanduser(out_dir.strip())) if out_dir.strip() else os.path.join(
        _CAPTURE_ROOT, datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as e:
        raise ToolFailure(f"Cannot create {directory}: {e}")

    browser = await _get_browser()
    ws_url = getattr(browser, "websocket_url", None) or getattr(getattr(browser, "info", None), "webSocketDebuggerUrl", None)
    if not ws_url:
        raise ToolFailure("The browser exposes no DevTools websocket to capture through.")

    capture = _BodyCapture(ws_url, pattern, list(resource_types or []), directory, max_body_mb * 1_048_576)
    try:
        await capture.start()
        # Auto-attach reaches the pages that already exist asynchronously. Wait
        # until each one is actually intercepting before saying so.
        pages = [
            t for t in (await capture.send("Target.getTargets")).get("targetInfos", [])
            if t.get("type") == "page"
        ]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while loop.time() < deadline:
            armed = sum(1 for s in capture.sessions.values() if s["type"] == "page" and s["armed"])
            if armed + len(capture.arm_errors) >= len(pages):
                break
            await asyncio.sleep(0.05)
    except Exception as e:
        await capture.stop(f"failed to start: {e}")
        raise ToolFailure(f"Could not start the capture: {e}")

    armed_pages = sum(1 for s in capture.sessions.values() if s["type"] == "page" and s["armed"])
    if pages and armed_pages == 0:
        await capture.stop("could not intercept on any page")
        raise ToolFailure("Could not intercept on any open page.\n" + capture.summary())
    _body_capture = capture
    _last_capture_dir = directory
    return (
        f"Capturing{note}. Tabs opened from now on are included from their first "
        f"request. Check with action=\"status\", end with action=\"stop\".\n{capture.summary()}"
    )


# ---------------------------------------------------------------------------
# Security inspection: HAR export, audit, storage inventory
# ---------------------------------------------------------------------------
# All three are passive: they read what the browser already holds or was already
# sent. The one request any of them makes is audit_security's fallback when the
# page load itself was not recorded, and its answer says so when that happens.


def _cdp(method: str, params: dict | None = None):
    """A raw CDP command for tab.send(), answered with the plain JSON result.

    For Audits, IndexedDB, CacheStorage and friends, whose nodriver bindings parse
    replies into dataclasses that break on any field newer than the bindings. A
    dict survives a Chrome update.
    """
    result = yield {"method": method, "params": params or {}}
    return result


def _lower_headers(headers: dict | None) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (headers or {}).items()}


def _is_loopback(host: str) -> bool:
    host = (host or "").strip("[]").lower()
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")


def _origin_of(url: str) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") else ""


# Names that usually mean "this is a credential". Deliberately loose: a false
# hit costs a line in a report, a miss costs a finding.
_SENSITIVE_NAME = re.compile(
    r"sess|(^|[^a-z])sid|auth|token|jwt|login|remember|refresh|secret|passw|api[-_]?key|bearer|credential",
    re.IGNORECASE,
)
_CSRF_NAME = re.compile(r"csrf|xsrf", re.IGNORECASE)
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*")


def _jwt_summary(token: str) -> tuple[str, list[str]]:
    """Decode a JWT's header and claims — no signature check, it is a read-out."""
    def decode(segment: str) -> Any:
        return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))

    try:
        head_b64, body_b64 = token.split(".")[:2]
        header, claims = decode(head_b64), decode(body_b64)
    except Exception:
        return "", []
    if not isinstance(header, dict) or not isinstance(claims, dict):
        return "", []
    parts = [f"alg={header.get('alg')}"]
    warnings: list[str] = []
    if str(header.get("alg", "")).lower() == "none":
        warnings.append("unsigned (alg=none)")
    for claim in ("iss", "aud", "scope", "role"):
        if claim in claims:
            parts.append(f"{claim}={str(claims[claim])[:60]}")
    exp = claims.get("exp")
    if isinstance(exp, (int, float)):
        days = (exp - time.time()) / 86400
        when = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%d")
        parts.append(f"exp={when} ({'expired' if days < 0 else f'{days:.0f}d left'})")
        if days > 30:
            warnings.append(f"valid for another {days:.0f} days")
    else:
        warnings.append("no exp claim, never expires")
    parts.append("claims: " + ", ".join(sorted(claims)[:12]))
    return "JWT " + ", ".join(parts), warnings


# -- HAR ---------------------------------------------------------------------------

_TEXTUAL_MIME = re.compile(r"^text/|json|javascript|xml|html|svg|x-www-form-urlencoded|event-stream|ndjson")


def _har_body(raw: bytes, mime: str) -> dict:
    if _TEXTUAL_MIME.search(mime or ""):
        try:
            return {"text": raw.decode("utf-8")}
        except UnicodeDecodeError:
            pass
    return {"text": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}


def _har_entry(req: dict, body: dict | None) -> dict:
    from urllib.parse import parse_qsl, urlsplit

    url = req["url"]
    started = req.get("wall_time") or 0
    started_iso = (
        datetime.fromtimestamp(started, tz=timezone.utc).isoformat(timespec="milliseconds")
        if started else "1970-01-01T00:00:00.000+00:00"
    )
    duration = float(req.get("duration_ms") or 0)
    http_version = req.get("protocol") or "http/1.1"
    # The wire headers (ExtraInfo) carry Cookie and Set-Cookie; the renderer's
    # copy does not. A HAR without them is useless for replaying a session.
    request_headers = req.get("request_headers_raw") or req.get("request_headers") or {}
    response_headers = req.get("response_headers_raw") or req.get("response_headers") or {}
    post = req.get("post_data")
    request: dict[str, Any] = {
        "method": req.get("method") or "GET",
        "url": url,
        "httpVersion": http_version,
        "cookies": [],
        "headers": [{"name": k, "value": v} for k, v in request_headers.items()],
        "queryString": [
            {"name": k, "value": v} for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True)
        ],
        "headersSize": -1,
        "bodySize": len(post.encode("utf-8")) if post else 0,
    }
    if post:
        request["postData"] = {
            "mimeType": _lower_headers(request_headers).get("content-type", ""),
            "text": post,
        }
    content: dict[str, Any] = {"size": 0, "mimeType": req.get("mime_type") or "x-unknown"}
    if body is not None:
        body = dict(body)
        content["size"] = body.pop("_size", 0)
        content.update(body)
    entry: dict[str, Any] = {
        "startedDateTime": started_iso,
        "time": duration,
        "request": request,
        "response": {
            "status": req.get("status") or 0,
            "statusText": req.get("status_text") or "",
            "httpVersion": http_version,
            "cookies": [],
            "headers": [{"name": k, "value": v} for k, v in response_headers.items()],
            "content": content,
            "redirectURL": req.get("redirect_to") or "",
            "headersSize": -1,
            "bodySize": req["size"] if req.get("size") is not None else -1,
        },
        "cache": {},
        "timings": {"blocked": -1, "dns": -1, "connect": -1, "ssl": -1, "send": 0, "wait": duration, "receive": 0},
        "_resourceType": str(req.get("type") or "other").lower(),
    }
    phases = _timing_phases(req)
    if phases:
        # HAR's connect includes ssl, as Chrome's does; -1 means "did not happen".
        entry["timings"] = {
            "blocked": round(phases.get("queued", -1), 3),
            "dns": round(phases.get("dns", -1), 3),
            "connect": round(phases.get("connect", -1), 3),
            "ssl": round(phases.get("tls", -1), 3),
            "send": round(phases.get("send", 0), 3),
            "wait": round(phases.get("wait", 0), 3),
            "receive": round(phases.get("download", 0), 3),
        }
    initiator = req.get("initiator")
    if initiator:
        # The field Chrome DevTools itself writes and reads back on import.
        entry["_initiator"] = {"type": initiator["type"]}
        frame = initiator.get("frame")
        if frame:
            entry["_initiator"].update(url=frame["url"], lineNumber=frame["line"] - 1)
        elif initiator.get("url"):
            entry["_initiator"].update(url=initiator["url"], lineNumber=initiator.get("line", 1) - 1)
    if req.get("messages"):
        entry["_eventSourceMessages"] = [
            {"eventName": m["event"], "eventId": m["id"], "data": m["data"]} for m in req["messages"]
        ]
    if req.get("remote_ip"):
        entry["serverIPAddress"] = req["remote_ip"].strip("[]")
    if req.get("failed") and req.get("status") is None:
        entry["_error"] = req.get("status_text") or "failed"
    if req.get("type") == "WebSocket":
        entry["_webSocketMessages"] = [
            {"type": "send" if f["dir"] == "sent" else "receive", "time": 0,
             "opcode": 1 if f["kind"] == "text" else 2, "data": f["data"]}
            for f in req.get("frames") or []
        ]
    return entry


@tool(title="Export network log as HAR")
async def export_har(
    file_path: Annotated[str, Field(description="Where to write the .har file.")],
    include_bodies: Annotated[
        bool,
        Field(description=(
            "Embed response bodies: from capture_bodies' files where there is one, "
            "otherwise whatever Chrome still holds. Off gives headers and timing only."
        )),
    ] = True,
    include_preserved_requests: Annotated[
        bool,
        Field(description="Also export the previous 3 navigations' requests, not just the current page's."),
    ] = True,
    url_filter: Annotated[
        str,
        Field(description='Only requests whose URL contains this substring, e.g. "/api/". Empty exports all.'),
    ] = "",
) -> str:
    """Write the network log to a HAR 1.2 file — importable into Burp, ZAP,
    Chrome DevTools, Charles and anything else that reads HAR.

    Headers are the ones that went over the wire, Cookie and Set-Cookie
    included, with POST bodies, status, timing, server IP and WebSocket frames.
    Response bodies come from capture_bodies' files where available — start a
    capture first for a HAR that has every body — and otherwise from Chrome's
    buffer, which only still holds recent ones on the current tab.

    The file holds live session cookies and tokens; treat it like a password.
    """
    tab = await _active_tab()
    import nodriver.cdp.network as cdp_net

    requests = list(_all_network_requests() if include_preserved_requests else _network_requests)
    if url_filter:
        requests = [r for r in requests if url_filter in r["url"]]
    if not requests:
        raise ToolFailure("No network requests collected to export." + (" (url_filter matched none)" if url_filter else ""))

    entries = []
    from_capture = from_chrome = without = 0
    for req in requests:
        body = None
        if include_bodies and req.get("type") != "WebSocket" and req.get("status") and not req.get("redirect_to"):
            path = req.get("captured_file")
            if path and os.path.isfile(path):
                with open(path, "rb") as f:
                    raw = f.read()
                body = {**_har_body(raw, req.get("mime_type", "")), "_size": len(raw)}
                from_capture += 1
            else:
                try:
                    text, is_b64 = await tab.send(cdp_net.get_response_body(cdp_net.RequestId(req["id"])))
                    raw = base64.b64decode(text) if is_b64 else text.encode("utf-8")
                    body = {**_har_body(raw, req.get("mime_type", "")), "_size": len(raw)}
                    from_chrome += 1
                except Exception:
                    without += 1
        entries.append(_har_entry(req, body))

    from importlib.metadata import PackageNotFoundError, version

    try:
        own_version = version("nodriver-mcp")
    except PackageNotFoundError:
        own_version = "dev"
    har = {"log": {
        "version": "1.2",
        "creator": {"name": "nodriver-mcp", "version": own_version},
        "pages": [],
        "entries": entries,
    }}
    target = os.path.abspath(os.path.expanduser(file_path))
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        data = json.dumps(har, ensure_ascii=False, indent=1)
        await asyncio.to_thread(_write_bytes, target, data.encode("utf-8"))
    except OSError as e:
        raise ToolFailure(f"Could not write {target}: {e}")
    lines = [f"Wrote {len(entries)} requests to {target} ({len(data) / 1_048_576:.2f} MB)."]
    if include_bodies:
        lines.append(
            f"Response bodies: {from_capture} from capture_bodies, {from_chrome} from Chrome's buffer, "
            f"{without} no longer available."
        )
        if without and not from_capture:
            lines.append("Start capture_bodies before browsing to get every body into the next export.")
    return "\n".join(lines)


# -- audit ---------------------------------------------------------------------------

def _csp_policies(value: str) -> list[dict[str, list[str]]]:
    """Parse one or more CSP headers. Chrome joins repeated headers with a newline."""
    policies = []
    for policy in re.split(r"[,\n]", value or ""):
        directives: dict[str, list[str]] = {}
        for part in policy.split(";"):
            tokens = part.strip().split()
            if tokens:
                directives.setdefault(tokens[0].lower(), [t.lower() for t in tokens[1:]])
        if directives:
            policies.append(directives)
    return policies


def _csp_findings(csp: str, report_only: str, has_xfo: bool) -> list[tuple[str, str]]:
    findings: list[tuple[str, str]] = []
    policies = _csp_policies(csp)
    if not policies:
        if report_only:
            findings.append(("WARN", "Content-Security-Policy is Report-Only — violations are logged, nothing is blocked."))
        else:
            findings.append(("WARN", "No Content-Security-Policy: an injected script runs with nothing to stop it."))
        if not has_xfo:
            findings.append(("WARN", "Neither X-Frame-Options nor CSP frame-ancestors: any site can frame this page (clickjacking)."))
        return findings

    def weak_everywhere(check) -> bool:
        # With several policies a source must pass all of them, so a weakness
        # only matters if every policy has it.
        return all(check(p) for p in policies)

    def script_sources(p: dict) -> list[str] | None:
        return p.get("script-src", p.get("default-src"))

    def unrestricted(p: dict) -> bool:
        return script_sources(p) is None

    def allows_inline(p: dict) -> bool:
        src = script_sources(p) or []
        hashed = any(s.startswith(("'nonce-", "'sha256-", "'sha384-", "'sha512-")) for s in src)
        return "'unsafe-inline'" in src and not hashed  # a nonce or hash switches unsafe-inline off

    def allows_eval(p: dict) -> bool:
        return "'unsafe-eval'" in (script_sources(p) or [])

    def allows_any_host(p: dict) -> bool:
        src = script_sources(p) or []
        if "'strict-dynamic'" in src:
            return False  # host and scheme sources are ignored under strict-dynamic
        return any(s in ("*", "http:", "https:", "data:", "blob:") for s in src)

    if weak_everywhere(unrestricted):
        findings.append(("WARN", "CSP has neither script-src nor default-src, so scripts are not restricted at all."))
    else:
        if weak_everywhere(allows_inline):
            findings.append(("WARN", "CSP script-src allows 'unsafe-inline' without a nonce or hash — injected inline scripts run."))
        if weak_everywhere(allows_eval):
            findings.append(("WARN", "CSP script-src allows 'unsafe-eval'."))
        if weak_everywhere(allows_any_host):
            findings.append(("WARN", "CSP script-src allows any host or scheme (*, https:, data: or blob:)."))
    if weak_everywhere(lambda p: "object-src" not in p and "default-src" not in p):
        findings.append(("INFO", "CSP does not restrict object-src (plugins)."))
    if weak_everywhere(lambda p: "base-uri" not in p):
        findings.append(("INFO", "CSP has no base-uri: an injected <base> tag can redirect relative script URLs."))
    if weak_everywhere(lambda p: "frame-ancestors" not in p) and not has_xfo:
        findings.append(("WARN", "Neither X-Frame-Options nor CSP frame-ancestors: any site can frame this page (clickjacking)."))
    return findings


def _header_findings(url: str, headers: dict[str, str]) -> list[tuple[str, str]]:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    findings: list[tuple[str, str]] = []
    https = parts.scheme == "https"
    if not https and not _is_loopback(parts.hostname or ""):
        findings.append(("WARN", "The page is served over plain HTTP — everything on it can be read and changed in transit."))
    if https:
        hsts = headers.get("strict-transport-security", "")
        if not hsts:
            findings.append(("WARN", "No Strict-Transport-Security: a first visit over http:// can be downgraded."))
        else:
            match = re.search(r"max-age\s*=\s*\"?(\d+)", hsts, re.IGNORECASE)
            age = int(match.group(1)) if match else 0
            if age < 15_552_000:
                findings.append(("WARN", f"HSTS max-age is {age}s, under the 180 days browsers' preload list asks for."))
            if "includesubdomains" not in hsts.lower():
                findings.append(("INFO", "HSTS does not cover subdomains (no includeSubDomains)."))
    xfo = headers.get("x-frame-options", "")
    if xfo and xfo.strip().lower() not in ("deny", "sameorigin"):
        findings.append(("INFO", f"X-Frame-Options {xfo!r} is not a value browsers honour (only DENY or SAMEORIGIN)."))
    has_xfo = xfo.strip().lower() in ("deny", "sameorigin")
    findings += _csp_findings(
        headers.get("content-security-policy", ""),
        headers.get("content-security-policy-report-only", ""),
        has_xfo,
    )
    if headers.get("x-content-type-options", "").strip().lower() != "nosniff":
        findings.append(("INFO", "No X-Content-Type-Options: nosniff — the browser may sniff content types."))
    referrer = headers.get("referrer-policy", "").lower()
    if any(p in referrer for p in ("unsafe-url", "no-referrer-when-downgrade")):
        findings.append(("WARN", f"Referrer-Policy {referrer!r} sends the full URL, query string included, to other sites."))
    elif not referrer:
        findings.append(("INFO", "No Referrer-Policy (browsers default to strict-origin-when-cross-origin)."))
    if not headers.get("permissions-policy"):
        findings.append(("INFO", "No Permissions-Policy."))
    if not headers.get("cross-origin-opener-policy"):
        findings.append(("INFO", "No Cross-Origin-Opener-Policy: pages this one opens keep a handle to it."))
    for name in ("server", "x-powered-by", "x-aspnet-version", "x-aspnetmvc-version", "x-generator"):
        value = headers.get(name, "")
        if value and re.search(r"\d", value):
            findings.append(("INFO", f"{name} discloses a version: {value[:80]}"))
    return findings


def _cors_findings(requests: list[dict]) -> list[tuple[str, str]]:
    seen: dict[str, tuple[str, str]] = {}
    for req in requests:
        headers = _lower_headers(req.get("response_headers_raw") or req.get("response_headers"))
        allow_origin = headers.get("access-control-allow-origin", "").strip()
        if not allow_origin:
            continue
        credentials = headers.get("access-control-allow-credentials", "").strip().lower() == "true"
        where = _origin_of(req["url"]) or req["url"][:80]
        if allow_origin == "null":
            # Any sandboxed iframe or data: page has origin "null", so this is
            # reachable from an attacker's page — with credentials, readably.
            seen.setdefault(f"null:{where}", (
                "WARN" if credentials else "INFO",
                f"{where} allows the origin 'null' (sandboxed iframes, data: and file: pages)"
                + (" with credentials." if credentials else "."),
            ))
        elif allow_origin == "*" and credentials:
            seen.setdefault(f"star:{where}", (
                "INFO",
                f"{where} sends Access-Control-Allow-Origin: * with Allow-Credentials: true — browsers "
                "refuse that pair, so it is a misconfiguration rather than an open door.",
            ))
    return list(seen.values())


def _cookie_findings(cookies: list[dict], page_host: str, https: bool) -> list[tuple[str, str]]:
    findings: list[tuple[str, str]] = []
    unflagged = []
    for c in cookies:
        name, domain = c.get("name", ""), c.get("domain", "")
        label = f"{name} ({domain})"
        sensitive = bool(_SENSITIVE_NAME.search(name)) and not _CSRF_NAME.search(name)
        if https and not c.get("secure"):
            findings.append(("WARN", f"{label} has no Secure flag — it is also sent over plain http://."))
        if not c.get("httpOnly"):
            if sensitive:
                findings.append(("WARN", f"{label} looks like a session or auth cookie and has no HttpOnly — page scripts, and so any XSS, can read it."))
            else:
                unflagged.append(name)
        same_site = c.get("sameSite")
        if same_site == "None" and sensitive:
            findings.append(("INFO", f"{label} is SameSite=None: sent on cross-site requests, so CSRF protection must come from elsewhere."))
        if domain.startswith(".") and sensitive and page_host.endswith(domain.lstrip(".")):
            findings.append(("INFO", f"{label} is scoped to every subdomain of {domain.lstrip('.')}."))
        expires = c.get("expires") or -1
        if sensitive and expires > 0 and (expires - time.time()) > 30 * 86400:
            findings.append(("INFO", f"{label} lives {(expires - time.time()) / 86400:.0f} more days."))
    if unflagged:
        findings.append(("INFO", f"Readable by page scripts (no HttpOnly): {', '.join(sorted(set(unflagged))[:15])}"))
    return findings


# The issue kinds a security review cares about, listed in full and in this
# order. Everything else (performance, quirks mode, contrast, lazy loading…)
# is summed up in one line.
_ISSUE_TITLES = {
    "MixedContentIssue": "Mixed content",
    "ContentSecurityPolicyIssue": "CSP violations",
    "CookieIssue": "Cookie problems",
    "CorsIssue": "CORS errors",
    "BlockedByResponseIssue": "Blocked by a response header (COEP/CORP)",
    "SRIMessageSignatureIssue": "Subresource integrity",
    "SharedArrayBufferIssue": "SharedArrayBuffer without cross-origin isolation",
    "GenericIssue": "Other reported problems",
    "DeprecationIssue": "Deprecated features in use",
}


def _issue_line(code: str, details: dict) -> str:
    if code == "CookieIssue":
        cookie = details.get("cookie") or {}
        name = cookie.get("name") or (details.get("rawCookieLine") or "")[:40]
        reasons = details.get("cookieExclusionReasons") or details.get("cookieWarningReasons") or []
        return f"{name} ({cookie.get('domain', '')}): {', '.join(reasons)} on {details.get('operation', '')}"
    if code == "ContentSecurityPolicyIssue":
        kind = {
            "kInlineViolation": "an inline script or style",
            "kEvalViolation": "eval()",
            "kWasmEvalViolation": "WebAssembly compilation",
            "kTrustedTypesSinkViolation": "a Trusted Types sink",
            "kTrustedTypesPolicyViolation": "a Trusted Types policy",
        }.get(details.get("contentSecurityPolicyViolationType", ""), "")
        blocked = details.get("blockedURL") or kind or "?"
        where = (details.get("sourceCodeLocation") or {}).get("url", "")
        mode = "would block (report-only)" if details.get("isReportOnly") else "blocked"
        return f"{details.get('violatedDirective', '?')} {mode} {blocked}" + (f" in {where}" if where else "")
    if code == "MixedContentIssue":
        return f"{details.get('resolutionStatus', '')}: {details.get('insecureURL', '')} on {details.get('mainResourceURL', '')}"
    if code == "CorsIssue":
        status = details.get("corsErrorStatus") or {}
        return f"{status.get('corsError', '?')} {(details.get('request') or {}).get('url', '')}"
    if code == "BlockedByResponseIssue":
        return f"{details.get('reason', '?')} {(details.get('request') or {}).get('url', '')}"
    if code == "DeprecationIssue":
        return str(details.get("type", "?"))
    values = [f"{k}={v}" for k, v in details.items() if isinstance(v, (str, int, bool)) and k not in ("frameId", "loaderId")]
    return ", ".join(values[:4]) or code



# Second-level labels under which registrations happen (example.co.uk). An
# approximation of the public suffix list, which is not worth a dependency for
# a grouping that only has to be right for the common cases.
_SECOND_LEVEL_LABELS = frozenset({"co", "com", "org", "net", "gov", "ac", "edu", "or", "ne", "go", "gv"})


def _site_of(host: str) -> str:
    """The registrable domain a host belongs to: cdn.example.co.uk -> example.co.uk."""
    host = (host or "").strip("[]").lower()
    if not host or re.fullmatch(r"[\d.]+", host) or ":" in host:
        return host  # an IP address is its own site
    labels = host.split(".")
    if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL_LABELS and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _domain_findings(page_url: str, requests: list[dict], no_sri: list[str]) -> tuple[str, list[tuple[str, str]]]:
    """Who this page talks to: first party versus every third party, by site."""
    from urllib.parse import urlsplit

    own = _site_of(urlsplit(page_url).hostname or "")
    stats: dict[str, dict] = {}
    for rec in requests:
        host = urlsplit(rec["url"]).hostname or ""
        if not host:
            continue  # data:, blob:
        s = stats.setdefault(_site_of(host), {"requests": 0, "bytes": 0, "types": {}, "hosts": set(),
                                               "cookies_in": False, "cookies_out": False})
        s["requests"] += 1
        s["bytes"] += rec.get("size") or 0
        s["types"][rec.get("type", "?")] = s["types"].get(rec.get("type", "?"), 0) + 1
        s["hosts"].add(host)
        if "cookie" in _lower_headers(rec.get("request_headers_raw")):
            s["cookies_out"] = True
        if "set-cookie" in _lower_headers(rec.get("response_headers_raw")):
            s["cookies_in"] = True
    findings: list[tuple[str, str]] = []
    for site, s in sorted(stats.items(), key=lambda kv: (kv[0] != own, -kv[1]["requests"])):
        types = ", ".join(f"{t} {n}" for t, n in sorted(s["types"].items(), key=lambda kv: -kv[1])[:4])
        extras = []
        if s["cookies_out"]:
            extras.append("receives cookies")
        if s["cookies_in"]:
            extras.append("sets cookies")
        if site != own and s["types"].get("Script"):
            extras.append("runs its own scripts here, with full access to the page")
        hosts = f" [{', '.join(sorted(s['hosts'])[:3])}{', …' if len(s['hosts']) > 3 else ''}]"
        findings.append(("INFO", (
            f"{'first party' if site == own else 'third party'} {site}{hosts}: {s['requests']} requests, "
            f"{s['bytes'] / 1024:.0f} KB ({types})" + (f"; {'; '.join(extras)}" if extras else "")
        )))
    if no_sri:
        findings.append(("INFO", (
            f"{len(no_sri)} script(s)/stylesheet(s) from other origins load without Subresource "
            f"Integrity, so whoever controls those hosts controls this page: "
            + ", ".join(u[:80] for u in no_sri[:5]) + (" …" if len(no_sri) > 5 else "")
        )))
    third = len(stats) - (1 if own in stats else 0)
    return f"Domains ({third} third part{'y' if third == 1 else 'ies'}, sites approximated without a suffix list)", findings


def _cache_findings(requests: list[dict], doc: dict | None) -> list[tuple[str, str]]:
    """Responses a shared cache (CDN, proxy) could store and hand to someone else."""
    findings: list[tuple[str, str]] = []
    flagged: set[str] = set()
    uncached_static = 0
    from_cache = 0
    for rec in requests:
        if not rec.get("status") or rec.get("redirect_to"):
            continue
        if rec.get("from_cache"):
            from_cache += 1
        response = _lower_headers(rec.get("response_headers_raw") or rec.get("response_headers"))
        request = _lower_headers(rec.get("request_headers_raw") or rec.get("request_headers"))
        cc = response.get("cache-control", "").lower()
        shared = (
            ("public" in cc or "s-maxage" in cc)
            and "private" not in cc and "no-store" not in cc
        )
        where = rec["url"].split("?")[0][:100]
        if shared and "set-cookie" in response and where not in flagged:
            flagged.add(where)
            findings.append(("WARN", (
                f"{where} sets a cookie and is cacheable by shared caches (Cache-Control: {cc}) — a CDN or "
                "proxy could serve that cookie to other users."
            )))
        elif (shared and ("cookie" in request or "authorization" in request)
              and rec.get("type") in ("Document", "XHR", "Fetch") and where not in flagged):
            flagged.add(where)
            findings.append(("WARN", (
                f"{where} was requested with credentials and is cacheable by shared caches "
                f"(Cache-Control: {cc}) — one user's response could be served to another."
            )))
        if rec.get("type") in ("Script", "Stylesheet", "Font", "Image") and not (
            cc or response.get("expires") or response.get("etag") or response.get("last-modified")
        ):
            uncached_static += 1
    if doc is not None:
        response = _lower_headers(doc.get("response_headers_raw") or doc.get("response_headers"))
        request = _lower_headers(doc.get("request_headers_raw") or doc.get("request_headers"))
        cc = response.get("cache-control", "").lower()
        if ("cookie" in request or "authorization" in request) and "no-store" not in cc and "private" not in cc:
            findings.append(("INFO", (
                "The page was requested with credentials and sends neither Cache-Control: no-store nor "
                "private, so it may stay in the browser's disk cache after logout"
                + (f" (Cache-Control: {cc})." if cc else ".")
            )))
    if uncached_static:
        findings.append(("INFO", f"{uncached_static} static asset(s) with no caching headers at all (no Cache-Control, Expires, ETag or Last-Modified)."))
    if from_cache:
        findings.append(("INFO", f"{from_cache} response(s) came from Chrome's cache; reload with ignore_cache to see what the server sends."))
    return findings


AuditCheck = Literal["headers", "tls", "cookies", "cache", "domains", "issues"]


@tool(title="Audit page security", read_only=True)
async def audit_security(
    checks: Annotated[
        list[AuditCheck] | None,
        Field(description=(
            'Which parts to run: "headers" (security headers, CSP analysis, CORS on '
            'every recorded response, version disclosure), "tls" (protocol, cipher, '
            'certificate of every origin the page talked to), "cookies" (flags of '
            'every cookie sent to those origins), "cache" (responses a CDN or proxy '
            'could serve to the wrong user), "domains" (first and third parties the '
            'page talks to, and third-party code loaded without integrity checks) and '
            '"issues" (what Chrome itself flagged: CSP violations, mixed content, '
            "rejected cookies, CORS errors). Omit for all."
        )),
    ] = None,
) -> str:
    """Passive security review of the selected page, from what the browser
    already has — a starting point for a manual test, not a verdict.

    WARN marks a concrete weakness, INFO context worth a look. Headers come from
    the recorded page load; if it was not recorded (a tab the server did not
    open), the page URL is fetched once from the page and the answer says so.
    Chrome's issues are collected from the moment the server first touches a
    tab, so on a tab it had not touched, reload the page for a full list.
    Cookie values are never printed — use get_cookies for those.
    """
    from urllib.parse import urlsplit

    tab = await _active_tab()
    fresh = (getattr(tab, "target_id", None), getattr(tab, "session_id", None)) not in _network_collection_enabled_tabs
    await _auto_enable_network_collection(tab)
    if fresh:
        await asyncio.sleep(0.5)  # Audits.enable replays what the renderer already reported
    await _refresh_targets(await _get_browser())
    page_url = tab.target.url if tab.target else ""
    parts = urlsplit(page_url or "")
    if parts.scheme not in ("http", "https"):
        raise ToolFailure(f"Nothing to audit on {page_url or 'this tab'} — navigate to an http(s) page first.")
    wanted = set(checks or ["headers", "tls", "cookies", "cache", "domains", "issues"])
    page_requests = list(_network_requests)

    def _is_page(rec: dict) -> bool:
        return rec["url"].split("#")[0] == page_url.split("#")[0] and bool(rec.get("status")) and not rec.get("redirect_to")

    doc = next((r for r in reversed(page_requests) if _is_page(r) and r.get("type") == "Document"), None)
    source = "the recorded page load"
    if doc is None and wanted & {"headers", "tls"}:
        # The load happened before collection was on (a tab opened by the page
        # itself, say). One same-origin fetch of the same URL gets the headers
        # through the network log, Set-Cookie and TLS details included.
        try:
            await _evaluate_value(
                tab,
                "fetch(location.href, {credentials: 'include', cache: 'no-store'}).then(r => r.status)",
                await_promise=True,
            )
            # The renderer's fetch promise can resolve before the Python CDP
            # handlers record its response. Wait for that record, not a fixed
            # grace period that produces false "no headers" warnings under load.
            deadline = asyncio.get_running_loop().time() + 5
            while True:
                doc = next((r for r in reversed(_network_requests) if _is_page(r)), None)
                if doc is not None or asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(.05)
            source = "a fresh fetch() of the page URL (the page load itself was not recorded)"
        except Exception as e:
            source = f"nothing — the page load was not recorded and re-fetching it failed: {e}"

    sections: list[tuple[str, list[tuple[str, str]]]] = []
    headers = _lower_headers((doc or {}).get("response_headers_raw") or (doc or {}).get("response_headers"))

    if "headers" in wanted:
        findings = _header_findings(page_url, headers) if doc else [("WARN", "No response headers to audit.")]
        findings += _cors_findings(page_requests)
        sections.append((f"Headers (from {source})", findings))

    if "tls" in wanted:
        findings = []
        by_origin: dict[str, dict] = {}
        for rec in ([doc] if doc else []) + page_requests:
            origin = _origin_of(rec["url"])
            if origin and origin not in by_origin and rec.get("status"):
                by_origin[origin] = rec
        for origin, rec in by_origin.items():
            host = urlsplit(origin).hostname or ""
            sec = rec.get("security")
            if origin.startswith("http://"):
                if not _is_loopback(host):
                    findings.append(("WARN", f"{origin}: plain HTTP, no TLS."))
                continue
            if not sec:
                continue
            valid_to = sec.get("valid_to") or 0
            days = (valid_to - time.time()) / 86400 if valid_to else None
            line = (
                f"{origin}: {sec['protocol']}, {sec['cipher']}"
                + (f", {sec['key_exchange']}" if sec.get("key_exchange") else "")
                + f"; cert {sec['subject']} by {sec['issuer']}"
                + (f", valid until {datetime.fromtimestamp(valid_to, tz=timezone.utc):%Y-%m-%d}" if valid_to else "")
            )
            level = "INFO"
            if sec["protocol"] in ("TLS 1.0", "TLS 1.1", "SSL 3.0"):
                level, line = "WARN", line + f" — {sec['protocol']} is deprecated and broken"
            # Certificates are short-lived now and renewed with weeks to spare, so
            # only the last week is worth a warning.
            if days is not None and days < 0:
                level, line = "WARN", line + " — the certificate has EXPIRED"
            elif days is not None and days < 7:
                level, line = "WARN", line + f" — expires in {days:.0f} days"
            if sec.get("ct") == "not-compliant":
                level, line = "WARN", line + " — not Certificate Transparency compliant"
            findings.append((level, line))
        sections.append(("TLS", findings or [("INFO", "No TLS details recorded (plain HTTP or nothing loaded).")]))

    if "cookies" in wanted:
        urls = sorted({_origin_of(r["url"]) + "/" for r in page_requests if _origin_of(r["url"])} | {page_url})[:50]
        try:
            cookies = (await tab.send(_cdp("Network.getCookies", {"urls": urls}))).get("cookies", [])
            findings = _cookie_findings(cookies, parts.hostname or "", parts.scheme == "https")
            title = f"Cookies ({len(cookies)} sent to {len(urls)} origin(s) of this page)"
        except Exception as e:
            findings, title = [("WARN", f"Could not read cookies: {e}")], "Cookies"
        sections.append((title, findings or [("INFO", "Nothing to flag.")]))

    if "cache" in wanted:
        sections.append(("Caching", _cache_findings(page_requests, doc) or [("INFO", "Nothing to flag.")]))

    if "domains" in wanted:
        try:
            no_sri = await _evaluate_value(tab, (
                "[...document.querySelectorAll('script[src], link[rel~=stylesheet][href]')]"
                ".filter(el => !el.integrity && new URL(el.src || el.href, location.href).origin !== location.origin)"
                ".map(el => el.src || el.href)"
            )) or []
        except Exception:
            no_sri = []
        title, findings = _domain_findings(page_url, page_requests, no_sri)
        sections.append((title, findings or [("INFO", "No requests recorded.")]))

    issue_lines: list[str] = []
    if "issues" in wanted:
        grouped: dict[str, list[str]] = {}
        target = _target_key(tab)
        for issue in [i for t, i in _audit_issues if t == target]:
            code = issue.get("code", "")
            details = next(iter((issue.get("details") or {}).values()), {}) or {}
            grouped.setdefault(code, []).append(_issue_line(code, details))
        for code in [c for c in _ISSUE_TITLES if c in grouped]:
            lines = list(dict.fromkeys(grouped[code]))
            issue_lines.append(f"  {_ISSUE_TITLES[code]} ({len(grouped[code])}):")
            issue_lines += [f"    {line[:200]}" for line in lines[:8]]
            if len(lines) > 8:
                issue_lines.append(f"    … {len(lines) - 8} more")
        others = sorted(c for c in grouped if c not in _ISSUE_TITLES)
        if others:
            issue_lines.append("  Not security-related: " + ", ".join(f"{c} ({len(grouped[c])})" for c in others))
        if not grouped:
            issue_lines.append("  none")

    warn = sum(1 for _, f in sections for level, _ in f if level == "WARN")
    info = sum(1 for _, f in sections for level, _ in f if level == "INFO")
    summary = f"{warn} WARN, {info} INFO"
    if "issues" in wanted:
        relevant = sum(len(v) for c, v in grouped.items() if c in _ISSUE_TITLES)
        summary += f", {relevant} security-related issue{'s' if relevant != 1 else ''} reported by Chrome"
    out = [f"Security audit of {page_url}", f"{summary}. Passive checks only; confirm before reporting."]
    for title, findings in sections:
        out.append(f"\n{title}")
        for level in ("WARN", "INFO"):
            out += [f"  {level}  {text}" for lvl, text in findings if lvl == level]
    if "issues" in wanted:
        out.append("\nReported by Chrome (DevTools Issues)")
        out += issue_lines
    return "\n".join(out)


# -- storage ---------------------------------------------------------------------------

def _storage_findings(area: str, items: list[list[str]], reveal: bool) -> tuple[list[str], list[tuple[str, str]]]:
    lines: list[str] = []
    findings: list[tuple[str, str]] = []

    def show(value: str, sensitive: bool) -> str:
        if reveal or not sensitive:
            return value[:120] + ("…" if len(value) > 120 else "")
        return f"{value[:6]}… ({len(value)} chars, reveal_values=true shows it)"

    def inspect_value(path: str, value: str) -> bool:
        """Flag credentials by name or shape; returns whether this one is."""
        jwt = _JWT_RE.search(value)
        named = bool(_SENSITIVE_NAME.search(path)) and not _CSRF_NAME.search(path)
        if not (jwt or named or value.lower().startswith("bearer ")):
            return False
        text = f"{area}[{path}] holds what looks like a credential — any script on this origin, so any XSS, can read it."
        if jwt:
            summary, warnings = _jwt_summary(jwt.group(0))
            if summary:
                text += f" {summary}."
            if warnings:
                text += " " + "; ".join(warnings).capitalize() + "."
        findings.append(("WARN", text))
        return True

    def walk(prefix: str, node: Any, depth: int) -> None:
        if depth > 3:
            return
        if isinstance(node, dict):
            for k, v in list(node.items())[:200]:
                walk(f"{prefix}.{k}", v, depth + 1)
        elif isinstance(node, list):
            for i, v in enumerate(node[:50]):
                walk(f"{prefix}[{i}]", v, depth + 1)
        elif isinstance(node, str):
            inspect_value(prefix, node)

    for key, value in items:
        sensitive = inspect_value(key, value)
        if not sensitive and value[:1] in "{[":
            try:
                before = len(findings)
                walk(key, json.loads(value), 0)
                sensitive = len(findings) > before
            except ValueError:
                pass
        lines.append(f"    {key} = {show(value, sensitive)}")
    return lines, findings


@tool(title="Inspect page storage", read_only=True)
async def inspect_storage(
    reveal_values: Annotated[
        bool,
        Field(description=(
            "Print values that look like credentials in full (up to 120 characters). "
            "Default false shows their first characters and length only."
        )),
    ] = False,
) -> str:
    """Everything the selected page's origin keeps in the browser: localStorage,
    sessionStorage, IndexedDB, Cache Storage, service workers and quota usage.

    Flags values that look like credentials — by key name, JWT shape or a
    "Bearer" prefix, also inside JSON values — because anything in web storage
    is readable by every script on the origin. JWTs are decoded (algorithm,
    expiry, claims; the signature is not checked).

    Read through DevTools, not page JavaScript, except for the list of service
    worker registrations. IndexedDB and Cache Storage are listed with their
    sizes, not dumped; use evaluate_script to read records.
    """
    tab = await _active_tab()
    await _refresh_targets(await _get_browser())
    page_url = tab.target.url if tab.target else ""
    origin = _origin_of(page_url or "")
    if not origin:
        raise ToolFailure(f"{page_url or 'This tab'} has no web origin — navigate to an http(s) page first.")

    out = [f"Storage for {origin}"]
    findings: list[tuple[str, str]] = []
    errors: list[str] = []

    try:
        quota = await tab.send(_cdp("Storage.getUsageAndQuota", {"origin": origin}))
        used = ", ".join(
            f"{u['storageType']} {u['usage'] / 1024:.1f} KB" for u in quota.get("usageBreakdown", []) if u.get("usage")
        )
        out.append(f"Usage: {quota.get('usage', 0) / 1024:.1f} KB" + (f" ({used})" if used else ""))
    except Exception as e:
        errors.append(f"quota: {e}")

    for area, is_local in (("localStorage", True), ("sessionStorage", False)):
        try:
            items = (await tab.send(_cdp("DOMStorage.getDOMStorageItems", {
                "storageId": {"securityOrigin": origin, "isLocalStorage": is_local},
            }))).get("entries", [])
        except Exception as e:
            errors.append(f"{area}: {e}")
            continue
        out.append(f"\n{area} ({len(items)} key{'s' if len(items) != 1 else ''})")
        lines, found = _storage_findings(area, items, reveal_values)
        out += lines[:60]
        if len(lines) > 60:
            out.append(f"    … {len(lines) - 60} more")
        findings += found

    try:
        names = (await tab.send(_cdp("IndexedDB.requestDatabaseNames", {"securityOrigin": origin}))).get("databaseNames", [])
        out.append(f"\nIndexedDB ({len(names)} database{'s' if len(names) != 1 else ''})")
        for db_name in names[:20]:
            db = (await tab.send(_cdp("IndexedDB.requestDatabase", {
                "securityOrigin": origin, "databaseName": db_name,
            }))).get("databaseWithObjectStores", {})
            stores = []
            for store in db.get("objectStores", [])[:30]:
                try:
                    count = (await tab.send(_cdp("IndexedDB.getMetadata", {
                        "securityOrigin": origin, "databaseName": db_name, "objectStoreName": store["name"],
                    }))).get("entriesCount", "?")
                except Exception:
                    count = "?"
                stores.append(f"{store['name']} ({count:g} entries)" if isinstance(count, (int, float)) else f"{store['name']} (? entries)")
                if _SENSITIVE_NAME.search(store["name"]):
                    findings.append(("INFO", f"IndexedDB {db_name}/{store['name']} may hold credentials — read it with evaluate_script."))
            out.append(f"    {db_name} v{db.get('version', '?')}: {', '.join(stores) or 'no object stores'}")
    except Exception as e:
        errors.append(f"IndexedDB: {e}")

    try:
        caches = (await tab.send(_cdp("CacheStorage.requestCacheNames", {"securityOrigin": origin}))).get("caches", [])
        out.append(f"\nCache Storage ({len(caches)} cache{'s' if len(caches) != 1 else ''})")
        for cache in caches[:20]:
            entries = await tab.send(_cdp("CacheStorage.requestEntries", {
                "cacheId": cache["cacheId"], "skipCount": 0, "pageSize": 5,
            }))
            urls = [e.get("requestURL", "") for e in entries.get("cacheDataEntries", [])]
            out.append(f"    {cache.get('cacheName')}: {entries.get('returnCount', len(urls))} entries" + (f", e.g. {', '.join(u[:80] for u in urls[:3])}" if urls else ""))
            if any(re.search(r"/api/|auth|token|user|account", u, re.IGNORECASE) for u in urls):
                findings.append(("INFO", f"Cache {cache.get('cacheName')!r} holds API or account responses — readable offline, and after logout unless cleared."))
    except Exception as e:
        errors.append(f"Cache Storage: {e}")

    try:
        registrations = await _evaluate_value(tab, (
            "navigator.serviceWorker ? navigator.serviceWorker.getRegistrations().then(rs => rs.map(r => ({"
            " scope: r.scope, script: (r.active || r.waiting || r.installing || {}).scriptURL || '',"
            " state: r.active ? 'active' : r.waiting ? 'waiting' : 'installing' }))) : []"
        ), await_promise=True) or []
        out.append(f"\nService workers ({len(registrations)})")
        out += [f"    {r['scope']} -> {r['script']} ({r['state']})" for r in registrations]
    except Exception as e:
        errors.append(f"service workers: {e}")

    try:
        cookies = (await tab.send(_cdp("Network.getCookies", {"urls": [page_url]}))).get("cookies", [])
        out.append(f"\nCookies sent to this page: {len(cookies)} (audit_security checks their flags)")
    except Exception as e:
        errors.append(f"cookies: {e}")

    if findings:
        out.append("\nFindings")
        out += [f"  {level}  {text}" for level, text in sorted(findings, key=lambda f: f[0] != "WARN")]
    if errors:
        out.append("\nCould not read: " + "; ".join(errors))
    return "\n".join(out)


@tool(title="Search captured bodies", read_only=True)
async def search_bodies(
    query: Annotated[str, Field(min_length=1, description="Text to look for, or a regular expression with regex=true.")],
    regex: Annotated[bool, Field(description="Treat query as a Python regular expression.")] = False,
    case_sensitive: Annotated[bool, Field(description="Match case exactly. Default false.")] = False,
    directory: Annotated[
        str,
        Field(description=(
            "A capture_bodies folder to search. Empty uses the running capture, or "
            "the most recent one."
        )),
    ] = "",
    max_results: Annotated[int, Field(ge=1, le=500, description="Stop after this many matches.")] = 50,
) -> str:
    """Find where a value shows up in the traffic capture_bodies recorded — in
    which response it first arrived, and which later requests sent it back.

    The usual question when following data through an app: where did this ID,
    token or price come from, and where does it go next. Results are in capture
    order, so the first hit is the first response that carried it; POST data
    and URLs from capture.jsonl are searched too, as the "sent" side.
    """
    folder = directory.strip()
    if not folder:
        folder = _body_capture.out_dir if _body_capture is not None else _last_capture_dir
    if not folder:
        raise ToolFailure("No capture to search yet — run capture_bodies first, or pass directory.")
    folder = os.path.abspath(os.path.expanduser(folder))
    manifest_path = os.path.join(folder, "capture.jsonl")
    if not os.path.isfile(manifest_path):
        raise ToolFailure(f"{folder} holds no capture.jsonl — not a capture_bodies folder.")
    try:
        pattern = re.compile(query if regex else re.escape(query), 0 if case_sensitive else re.IGNORECASE)
    except re.error as e:
        raise ToolFailure(f"Invalid regular expression: {e}")

    entries = []
    with open(manifest_path, encoding="utf-8") as f:
        for line in f:
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
    entries.sort(key=lambda e: e.get("seq", 0))

    def snippet(text: str, match: re.Match) -> str:
        start, end = max(match.start() - 60, 0), min(match.end() + 60, len(text))
        return ("…" if start else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")

    received: list[str] = []
    sent: list[str] = []
    bodies_hit = 0
    for entry in entries:
        if len(received) + len(sent) >= max_results:
            break
        label = f"{entry.get('file', '?')}  {entry.get('method', '')} {entry.get('url', '')[:120]}  {entry.get('status', '')}"
        for field in ("url", "post_data"):
            value = entry.get(field) or ""
            m = pattern.search(value)
            if m:
                where = "URL" if field == "url" else "POST data"
                sent.append(f"  #{entry.get('seq')} {entry.get('method', '')} {entry.get('url', '')[:120]}\n    in {where}: {snippet(value, m)}")
        path = os.path.join(folder, entry.get("file", ""))
        if not entry.get("file") or not os.path.isfile(path):
            continue
        with open(path, "rb") as f:
            raw = f.read(50_000_000)
        text = raw.decode("utf-8", errors="replace")
        matches = list(pattern.finditer(text))
        if not matches:
            continue
        bodies_hit += 1
        received.append(f"  {label}  ({len(matches)} match{'es' if len(matches) != 1 else ''})")
        for m in matches[:3]:
            line_no = text.count("\n", 0, m.start()) + 1
            received.append(f"    line {line_no}: {snippet(text, m)}")

    if not received and not sent:
        return f"{query!r} does not appear in the {len(entries)} captured responses in {folder}, nor in their URLs or POST data."
    out = [f"{query!r} in {folder}:"]
    if received:
        out.append(f"Received in {bodies_hit} of {len(entries)} response bodies (first arrival first):")
        out += received
    if sent:
        out.append("Sent in requests:")
        out += sent
    if len(received) + len(sent) >= max_results:
        out.append(f"(stopped at max_results={max_results})")
    return "\n".join(out)


@tool(title="Wait for element", read_only=True, open_world=True)
async def wait_for_selector(
    selector: Annotated[
        str,
        Field(description='CSS selector to wait for, e.g. "#login" or ".results .item".'),
    ],
    timeout: Annotated[
        int, Field(gt=0, description="Maximum wait in milliseconds before giving up.")
    ] = 30000,
    visible: Annotated[
        bool,
        Field(description=(
            "Also require the element to have a non-zero size. Use this with "
            "frameworks that insert an element into the DOM before rendering it — "
            "presence alone would otherwise resolve too early."
        )),
    ] = False,
) -> str:
    """Wait until an element matching a CSS selector appears on the page.

    The structural counterpart to wait_for: use it when you know the markup but
    not the wording, or when the wording is localised.

    Polls about three times a second and returns as soon as the element shows
    up. Unlike wait_for it does not return a snapshot, so follow with
    take_snapshot when you intend to interact.
    """
    tab = await _active_tab()
    sel = json.dumps(selector)
    if visible:
        expr = ("(() => { const el = document.querySelector(%s); if (!el) return false; "
                "const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })()" % sel)
    else:
        expr = "!!document.querySelector(%s)" % sel
    timeout_s = timeout / 1000
    start = time.time()
    last_error = ""
    while time.time() - start < timeout_s:
        try:
            if await _evaluate_value(tab, expr):
                return f"Element '{selector}' found."
        except Exception as e:
            # A selector that does not parse will never start parsing, so
            # waiting out the timeout only hides the real problem.
            if "SyntaxError" in str(e) or "not a valid selector" in str(e):
                raise ToolFailure(f"Invalid selector '{selector}': {e}")
            last_error = str(e)
        await asyncio.sleep(0.3)
    msg = f"Timeout: '{selector}' did not appear within {timeout}ms."
    if last_error:
        msg += f" Last error while polling: {last_error}"
    return msg


@tool(title="Save page as PDF")
async def save_pdf(
    file_path: Annotated[str, Field(description="Local path to write the .pdf file to.")],
    landscape: Annotated[
        bool, Field(description="Use landscape orientation instead of portrait.")
    ] = False,
    print_background: Annotated[
        bool,
        Field(description=(
            "Include background colours and images. Default true, which resembles the "
            "page as seen on screen; false gives the leaner print view."
        )),
    ] = True,
) -> str:
    """Export the current page to a PDF using Chrome's print-to-PDF.

    Renders the entire document rather than just the viewport, and applies the
    page's print stylesheet — so the result can differ from the screen layout.

    A good way to archive a rendered page as one file. For a pixel-accurate copy
    of what is on screen, use take_screenshot with full_page instead.
    """
    tab = await _active_tab()
    import nodriver.cdp.page as cdp_page
    result = await tab.send(cdp_page.print_to_pdf(
        landscape=landscape,
        print_background=print_background,
        transfer_mode="ReturnAsBase64",
    ))
    data = result[0] if isinstance(result, tuple) else result
    with open(file_path, "wb") as f:
        f.write(base64.b64decode(data))
    return f"PDF saved to {file_path}."


@tool(title="Clear cookies", destructive=True, idempotent=True)
async def clear_cookies() -> str:
    """Delete every cookie in the browser.

    Browser-wide, not per site and not per tab — this logs you out of everything
    at once, with no undo. Restore a previous state with load_session if you
    have one saved.

    Useful for testing a first-time-visitor flow or resetting a consent banner
    decision. localStorage is left untouched, so sites that keep state there may
    still recognise you.
    """
    tab = await _active_tab()
    import nodriver.cdp.network as cdp_net
    await tab.send(cdp_net.clear_browser_cookies())
    return "All cookies cleared."


@tool(title="Set browser launch flags", destructive=True)
async def set_browser_flags(
    translate: Annotated[
        bool | None,
        Field(description=(
            "True allows Chrome's Google Translate popup, false suppresses it. Omit to "
            "leave unchanged. Suppressed by default, because the popup covers page "
            "content and swallows clicks."
        )),
    ] = None,
    extensions: Annotated[
        bool | None,
        Field(description=(
            "True allows externally-installed Chrome extensions, false blocks them. "
            'Omit to leave unchanged. Blocked by default, so no "an extension requires '
            'your attention" prompt appears. manage_extensions offers the same switch '
            "plus listing and loading."
        )),
    ] = None,
    extra_args: Annotated[
        list[str] | None,
        Field(description=(
            "Replace the set of extra Chrome launch flags with this list, e.g. "
            '["--lang=de-DE", "--window-size=1280,800"]. A leading "--" is added if '
            "missing. Pass [] to clear them, omit to leave unchanged. This replaces "
            "the list rather than appending to it."
        )),
    ] = None,
    restart: Annotated[
        bool,
        Field(description=(
            "Restart Chrome now so the flags take effect, closing all open pages. "
            "Default true; false defers them to the next browser start."
        )),
    ] = True,
    startup_mode: Annotated[
        Literal["new_tab", "urls", "restore"] | None,
        Field(description=(
            "Save this persistent profile's startup mode: new_tab (default), urls "
            "(open startup_urls), or restore (resume the last open tabs automatically). "
            "Select a persistent profile with use_profile first. Omit to leave unchanged. "
            "The choice survives MCP restarts; restart=False applies it on the next launch."
        )),
    ] = None,
    startup_urls: Annotated[
        list[str] | None,
        Field(description=(
            "One or more absolute HTTP(S) URLs, required with startup_mode='urls'. "
            "Only valid together with that mode."
        )),
    ] = None,
) -> str:
    """Change Chrome's launch flags at runtime, and show the current ones.

    Call with no arguments at all to just read the effective configuration —
    that form changes nothing.

    These are launch-time flags, so applying them restarts Chrome and closes
    every open page; on an ephemeral profile that also drops its cookies. Values
    set here override the NODRIVER_ENABLE_* environment variables.

    Startup mode is saved per persistent profile: new_tab, urls or restore.
    With restart=False, current tabs stay open and the saved choice applies next
    time. Unlike the other flags, this choice survives MCP server restarts.
    Saved MCP startup choices take precedence over Chrome's startup setting.
    """
    global _enable_translate, _enable_extensions, _extra_browser_args
    changed = []
    profile_dir = _active_profile_dir()
    if startup_urls is not None and startup_mode != "urls":
        raise ToolFailure("Pass startup_urls only with startup_mode='urls'.")
    if startup_mode is not None:
        if _connect_target() is not None or not profile_dir:
            raise ToolFailure("Select a persistent profile with use_profile before configuring startup.")
        urls = _validate_startup_urls(startup_urls) if startup_mode == "urls" else []
        # Validate before saving or changing any runtime flags. Never rewrite a
        # running Chrome's Preferences: it would overwrite those changes later.
        config = {"mode": startup_mode, "urls": urls}
        _write_profile_json(os.path.join(profile_dir, "nodriver-startup.json"), config)
        changed.append(f"startup_mode={startup_mode} (saved for this profile)")
    startup = _profile_startup_config(profile_dir)
    if translate is not None:
        _enable_translate = translate
        changed.append(f"translate={'on' if translate else 'off'}")
    if extensions is not None:
        _enable_extensions = extensions
        changed.append(f"extensions={'on' if extensions else 'off'}")
    if extra_args is not None:
        cleaned = []
        for a in extra_args:
            a = (a or "").strip()
            if not a:
                continue
            if not a.startswith("-"):
                a = "--" + a
            cleaned.append(a)
        _extra_browser_args = cleaned
        changed.append(f"extra_args={cleaned or '(cleared)'}")

    eff_t = _feature_enabled(_enable_translate, "NODRIVER_ENABLE_TRANSLATE")
    eff_e = _feature_enabled(_enable_extensions, "NODRIVER_ENABLE_EXTENSIONS")
    effective = []
    if not eff_t:
        effective.append("--disable-features=Translate")
    if not eff_e:
        effective.append("--disable-extensions")
    effective.extend(_extra_browser_args)
    status = (
        f"Google Translate popup: {'enabled' if eff_t else 'disabled'} | "
        f"External extensions: {'enabled' if eff_e else 'disabled'}\n"
        f"Extra flags: {_extra_browser_args or '(none)'}\n"
        f"Effective launch flags: {effective or '(none)'}\n"
        f"Saved startup: {json.dumps(startup) if startup else '(Chrome profile setting; default new_tab)'}"
    )

    if not changed:
        return f"Current browser flags:\n{status}\n(Pass startup_mode= / translate= / extensions= / extra_args= to change.)"

    msg = "Updated: " + ", ".join(changed) + f"\n{status}"
    if restart:
        was = await _stop_browser()
        msg += "\nBrowser " + (
            "stopped; relaunches with the new flags on the next action."
            if was else "will start with these flags on the next action."
        )
    else:
        msg += "\nUse close_browser (or restart) for the change to take effect."
    return msg


# ---------------------------------------------------------------------------
# Chrome extensions
# ---------------------------------------------------------------------------

def _active_profile_dir() -> str | None:
    """The user-data-dir currently in use, or None for an ephemeral profile."""
    return _selected_profile_dir or os.environ.get("NODRIVER_USER_DATA_DIR") or None


def _is_branded_chrome() -> bool:
    """Whether the browser is an official Google Chrome build.

    Verified on Chrome 151: branded builds ignore --load-extension outright —
    the switch is on the command line, --enable-unsafe-extension-debugging is
    set and DisableLoadExtensionCommandLineSwitch is off, yet the extension is
    never registered. Chromium and Chrome for Testing still honour it.
    """
    path = os.environ.get("NODRIVER_BROWSER_PATH") or ""
    if not path:
        try:
            from nodriver.core.config import find_chrome_executable

            path = str(find_chrome_executable() or "")
        except Exception:
            return False
    low = path.replace("\\", "/").lower()
    if "for testing" in low or "for-testing" in low or "chromium" in low:
        return False
    return "google/chrome" in low or low.endswith("/google chrome")


_UNPACKED_UNSUPPORTED = (
    "Note: this is an official Google Chrome build, which ignores "
    "--load-extension since v137 — the extension will NOT actually load. "
    "Working alternatives: install the extension from the Chrome Web Store "
    "into a persistent profile (survives restarts, then just use "
    'manage_extensions("on")), or point NODRIVER_BROWSER_PATH at Chromium / '
    "Chrome for Testing, which still support unpacked extensions."
)


def _extension_display_name(version_dir: str, manifest: dict) -> str:
    """Resolve a manifest name, following __MSG_key__ into _locales/."""
    name = manifest.get("name", "")
    if not name.startswith("__MSG_"):
        return name or "(unnamed)"
    key = name[len("__MSG_"):].rstrip("_")
    locales = [manifest.get("default_locale", ""), "en", "en_US"]
    for loc in [x for x in locales if x]:
        messages = os.path.join(version_dir, "_locales", loc, "messages.json")
        if not os.path.isfile(messages):
            continue
        try:
            with open(messages, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            continue
        entry = data.get(key) or next(
            (v for k, v in data.items() if k.lower() == key.lower()), None
        )
        if isinstance(entry, dict) and entry.get("message"):
            return entry["message"]
    return name


def _scan_profile_extensions(profile_dir: str) -> list[dict]:
    """Extensions installed in a profile, newest version of each."""
    found: list[dict] = []
    root = os.path.join(profile_dir, "Default", "Extensions")
    if not os.path.isdir(root):
        return found
    for ext_id in sorted(os.listdir(root)):
        id_dir = os.path.join(root, ext_id)
        if not os.path.isdir(id_dir):
            continue
        versions = sorted(d for d in os.listdir(id_dir) if os.path.isdir(os.path.join(id_dir, d)))
        if not versions:
            continue
        version_dir = os.path.join(id_dir, versions[-1])
        manifest_path = os.path.join(version_dir, "manifest.json")
        try:
            with open(manifest_path, encoding="utf-8") as fh:
                manifest = json.load(fh)
        except Exception:
            continue
        found.append({
            "id": ext_id,
            "name": _extension_display_name(version_dir, manifest),
            "version": manifest.get("version", versions[-1]),
        })
    return found


@tool(title="Route traffic through a proxy", destructive=True)
async def set_proxy(
    server: Annotated[
        str | None,
        Field(description=(
            'Proxy to route through, e.g. "http://198.51.100.7:8080" or '
            '"socks5://198.51.100.7:1080". A bare "host:port" is treated as http. '
            'Pass "" to remove the proxy; omit it to leave the current one alone.'
        )),
    ] = None,
    username: Annotated[
        str,
        Field(description=(
            "Username, for a proxy that demands authentication. Chrome ignores "
            "credentials embedded in the proxy URL, so they have to be given here."
        )),
    ] = "",
    password: Annotated[
        str, Field(description="Password that goes with `username`.")
    ] = "",
    bypass: Annotated[
        str,
        Field(description=(
            'Hosts to reach directly, Chrome\'s own syntax, e.g. '
            '"localhost;127.0.0.1;*.internal". Empty string sends everything '
            "through the proxy."
        )),
    ] = "",
    restart: Annotated[
        bool,
        Field(description=(
            "Restart Chrome now so the proxy takes effect, closing all open pages. "
            "Default true; false defers it to the next browser start."
        )),
    ] = True,
) -> str:
    """Send this browser's traffic through a proxy, with credentials if it wants them.

    The proxy itself is a launch flag, so it needs a browser restart — which on an
    ephemeral profile also drops its cookies. Authentication is handled live: an
    authenticating proxy stops Chrome at a native dialog that no page and no other
    CDP command can dismiss, so the page just never loads and nothing says why.

    Answering it means enabling the Fetch domain, which pauses every request for a
    round trip, so that only happens when a username is actually set. A proxy that
    does not ask for credentials costs nothing extra.

    Call with no arguments to see what is configured. The password is never echoed
    back. Values set here override the NODRIVER_PROXY environment variable.
    """
    global _proxy_config
    # None means "not given" and "" means "remove": without that distinction there
    # is no way to ask for the current setting without also clearing it.
    if server is None and not username and not password and not bypass:
        current = _proxy_config.get("server") or os.environ.get("NODRIVER_PROXY", "")
        if not current:
            return (
                "No proxy configured. Pass server= to set one, and username/password "
                "if it authenticates."
            )
        source = "set_proxy" if _proxy_config.get("server") else "NODRIVER_PROXY"
        auth = "with credentials" if _proxy_config.get("username") else "no credentials"
        bypass_note = f", bypass={_proxy_config['bypass']}" if _proxy_config.get("bypass") else ""
        return f"Proxy: {current} ({auth}, from {source}){bypass_note}"

    if server and "://" not in server:
        server = f"http://{server}"
    if password and not username:
        raise ToolFailure("A password without a username. Pass both, or neither.")

    _proxy_config = (
        {"server": server, "username": username, "password": password, "bypass": bypass}
        if server else {}
    )
    # A new proxy means new sessions have to be re-armed, and a removed one means
    # the old handlers must not linger.
    _proxy_auth_sessions.clear()
    _proxy_auth_tabs.clear()

    if not server:
        msg = "Proxy removed; traffic goes direct."
    else:
        auth = "with credentials" if username else "no credentials"
        msg = f"Proxy set to {server} ({auth})."
        if bypass:
            msg += f" Bypassing: {bypass}."
    if restart:
        was = await _stop_browser()
        msg += " Browser " + (
            "stopped; it relaunches with this on the next action."
            if was else "will start with this on the next action."
        )
    else:
        msg += " Not applied yet — it takes effect the next time Chrome starts."
    return msg


@tool(title="Manage Chrome extensions", destructive=True)
async def manage_extensions(
    action: Annotated[
        Literal["list", "on", "off", "load", "unload"],
        Field(description=(
            '"list" shows the extensions installed in the active profile plus the '
            "current state, and changes nothing. \"on\" and \"off\" flip the master "
            'switch. "load" registers an unpacked extension from `path` and implies '
            '"on". "unload" stops loading `path`, or every unpacked extension when '
            '`path` is empty. Every action except "list" restarts the browser.'
        )),
    ] = "list",
    path: Annotated[
        str,
        Field(description=(
            "Folder containing the extension's manifest.json, for \"load\" and "
            '"unload". Ignored by the other actions.'
        )),
    ] = "",
) -> str:
    """List, enable, disable or load Chrome extensions.

    Two separate mechanisms are in play. The master switch: Chrome runs with
    --disable-extensions by default, so extensions installed in the profile stay
    dark until it is turned on. And unpacked extensions loaded from a folder on
    disk. The master switch governs both — with it off, unpacked extensions stay
    registered but do not load.

    "load" only works on Chromium or Chrome for Testing. Official Google Chrome
    builds have ignored --load-extension since v137 (still true on Chrome 151,
    even with --enable-unsafe-extension-debugging), and this tool says so rather
    than pretending it worked. On official Chrome the working path is: install
    the extension once from the Web Store into a persistent profile, then switch
    it on with "on".

    Extensions only persist in a persistent profile — on the default ephemeral
    one nothing can stay installed.
    """
    global _enable_extensions, _loaded_extensions
    act = (action or "list").strip().lower()
    profile_dir = _active_profile_dir()

    if act == "list":
        master_on = _feature_enabled(_enable_extensions, "NODRIVER_ENABLE_EXTENSIONS")
        lines = [
            f"Master switch: extensions are {'ENABLED' if master_on else 'DISABLED'} "
            f"(--disable-extensions {'not set' if master_on else 'active'})",
        ]
        if profile_dir:
            installed = _scan_profile_extensions(profile_dir)
            lines.append(f"\nInstalled in profile ({len(installed)}) — {profile_dir}:")
            if installed:
                lines.extend(f"  {e['name']} v{e['version']}  [{e['id']}]" for e in installed)
            else:
                lines.append(
                    "  (none — install one from the Chrome Web Store in this browser; it then persists)"
                )
        else:
            lines.append(
                "\nActive profile is ephemeral, so nothing can stay installed. "
                "Switch to a persistent profile first (use_profile)."
            )
        lines.append(f"\nUnpacked extensions registered from disk ({len(_loaded_extensions)}):")
        if _loaded_extensions:
            if not master_on:
                marker = '  <- not loaded, master switch is off (use "on")'
            elif _is_branded_chrome():
                marker = "  <- ignored by this Chrome build"
            else:
                marker = ""
            lines.extend(f"  {p}{marker}" for p in _loaded_extensions)
        else:
            lines.append("  (none)")
        return "\n".join(lines)

    if act in ("on", "off"):
        _enable_extensions = act == "on"
        was = await _stop_browser()
        extra = ""
        if _loaded_extensions:
            extra = (
                f" The {len(_loaded_extensions)} registered unpacked extension(s) "
                + ("load again." if _enable_extensions else "stay registered but are not loaded.")
            )
        return (
            f"Extensions {'enabled' if _enable_extensions else 'disabled'}. Browser "
            + ("stopped; relaunches with the change on the next action."
               if was else "will start with this setting on the next action.")
            + extra
        )

    if act == "load":
        target = (path or "").strip().strip('"')
        if not target:
            return 'Error: "load" needs path= pointing at the extension folder.'
        if not os.path.isdir(target):
            raise ToolFailure(f"Not a directory: {target}")
        if not os.path.isfile(os.path.join(target, "manifest.json")):
            raise ToolFailure(f"No manifest.json in {target} — point at the folder that contains it.")
        if target in _loaded_extensions:
            return f"Already loaded: {target}"
        _loaded_extensions.append(target)
        _enable_extensions = True
        was = await _stop_browser()
        msg = (
            f"Will load unpacked extension: {target}\n"
            f"Loaded unpacked ({len(_loaded_extensions)} total), extensions enabled. Browser "
            + ("stopped; relaunches with it on the next action."
               if was else "will start with it on the next action.")
        )
        if _is_branded_chrome():
            msg += f"\n\n{_UNPACKED_UNSUPPORTED}"
        return msg

    if act == "unload":
        target = (path or "").strip().strip('"')
        if target and target not in _loaded_extensions:
            return f"Not currently loaded: {target}"
        removed = [target] if target else list(_loaded_extensions)
        if not removed:
            return "No unpacked extensions are loaded."
        _loaded_extensions = [p for p in _loaded_extensions if p not in removed]
        was = await _stop_browser()
        return (
            f"Unloaded {len(removed)} unpacked extension(s). Browser "
            + ("stopped; relaunches without them on the next action."
               if was else "will start without them on the next action.")
        )

    return f'Error: unknown action "{action}". Use list / on / off / load / unload.'


# ---------------------------------------------------------------------------
# Worker introspection (used by the multiplexer, hidden from clients)
# ---------------------------------------------------------------------------

@tool(title="Browser status", read_only=True)
async def browser_status() -> str:
    """Report this worker's browser state as JSON, without ever launching Chrome.

    Internal plumbing for the multiplexer's list_browsers, which has to describe
    every browser slot without starting the ones that were never used. Every
    other read-only tool would launch Chrome on the spot to answer.
    """
    attached = _connect_target()
    alive = bool(_browser is not None and (attached or not _browser.stopped))
    tabs: list[dict[str, str]] = []
    if alive and _browser is not None:
        for t in _browser.tabs:
            try:
                tabs.append({"url": t.target.url or "", "title": t.target.title or ""})
            except Exception:
                pass
    # The directory Chrome was actually launched on, which for a throwaway
    # profile is a temp dir nobody named — and the thing whose removal on
    # shutdown is worth being able to check.
    live_dir = None
    if _browser is not None:
        live_dir = str(getattr(getattr(_browser, "config", None), "user_data_dir", "") or "") or None
    return json.dumps({
        "pid": os.getpid(),
        "chrome_running": alive,
        "attached_to": f"{attached[0]}:{attached[1]}" if attached else None,
        "profile": _selected_profile_name or ("(attached)" if attached else "temp"),
        "profile_dir": _selected_profile_dir,
        "user_data_dir": live_dir,
        "tab_count": len(tabs),
        "tabs": tabs[:20],
        "selected_target_id": _selected_target_id,
    })


# ---------------------------------------------------------------------------
# Chrome profile (user-data-dir) management
# ---------------------------------------------------------------------------

@tool(title="List profiles", read_only=True)
async def list_profiles() -> str:
    """List persistent Chrome profiles and show which one is active.

    By default the browser runs on a fresh ephemeral temp profile that is
    deleted when the session ends. That default is what lets several nodriver
    instances — Claude Desktop, Claude Code, the VS Code extension — run at the
    same time without fighting over one profile directory.

    Persistent profiles keep cookies, logins and installed extensions across
    sessions. Create one with create_profile, switch with use_profile, and
    return to ephemeral with use_temp_profile.
    """
    os.makedirs(_PROFILES_DIR, exist_ok=True)
    names = sorted(
        d for d in os.listdir(_PROFILES_DIR)
        if os.path.isdir(os.path.join(_PROFILES_DIR, d))
    )
    running = bool(_browser and not _browser.stopped)
    attached = _connect_target()
    active = (
        f"attached to the running browser at {attached[0]}:{attached[1]} (no profile of ours)"
        if attached
        else (_selected_profile_name or "temp (ephemeral, auto-deleted)")
    )
    lines = [
        f"Active profile: {active}",
        f"Browser running: {running}",
        "",
        f"Persistent profiles ({len(names)}) under {_PROFILES_DIR}:",
    ]
    if not names:
        lines.append("  (none yet — create one with create_profile)")
    for n in names:
        mark = "  <- ACTIVE" if n == _selected_profile_name else ""
        lines.append(f"  - {n}{mark}")
    lines += [
        "",
        "Default = ephemeral temp profile per session. Switch with use_profile(name); "
        "return to ephemeral with use_temp_profile().",
    ]
    return "\n".join(lines)


@tool(title="Create profile", idempotent=True)
async def create_profile(
    name: Annotated[
        str,
        Field(description=(
            'Profile name, e.g. "google-login". Only letters, digits, "-" and "_" are '
            "kept; any other character is stripped out."
        )),
    ],
    activate: Annotated[
        bool,
        Field(description=(
            "Switch to the new profile straight away. That restarts the browser and "
            "closes all open pages. Default false, which only creates the directory."
        )),
    ] = False,
    restore_tabs: Annotated[
        bool,
        Field(description=(
            "Restore the last open tabs automatically when this profile restarts. "
            "Default false (new tab). Only applies when creating "
            "a new profile; existing Chrome settings are preserved."
        )),
    ] = False,
) -> str:
    """Create a named persistent Chrome profile — a reusable user-data dir.

    A persistent profile keeps cookies, logins and Web Store extensions between
    runs. By default it starts with a new tab. Set restore_tabs=True to resume
    the last tabs, or configure new_tab / urls / restore later with
    set_browser_flags(startup_mode=...). It is the sturdier
    alternative to save_session / load_session.

    Creating one is harmless by itself: nothing changes until you activate it,
    here or via use_profile. An existing profile of the same name is left
    untouched rather than overwritten. Profiles live under
    ~/.nodriver-mcp/profiles/<name>.

    Only one browser instance can use a given profile at a time, so give
    concurrent setups different names.
    """
    safe = _safe_profile_name(name)
    if not safe:
        raise ToolFailure("Invalid profile name. Use letters, digits, '-' or '_'.")
    path = os.path.join(_PROFILES_DIR, safe)
    existed = os.path.isdir(path)
    os.makedirs(path, exist_ok=True)
    if not existed:
        default_dir = os.path.join(path, "Default")
        os.makedirs(default_dir, exist_ok=True)
        with open(os.path.join(default_dir, "Preferences"), "w", encoding="utf-8") as f:
            json.dump({"session": {"restore_on_startup": 1 if restore_tabs else 5}}, f)
        if restore_tabs:
            _write_profile_json(os.path.join(path, "nodriver-startup.json"), {"mode": "restore", "urls": []})
    msg = f"Profile '{safe}' {'already exists' if existed else 'created'} at {path}."
    if activate:
        await _restart_browser_with(path, safe)
        msg += f"\nActivated — the browser will use profile '{safe}' on the next action."
    else:
        msg += f"\nActivate it with use_profile(\"{safe}\")."
    return msg


async def _probe_devtools_endpoint(host: str, port: int, timeout: float = 3.0) -> str:
    """Return "" if a DevTools endpoint answers at host:port, else why not.

    Attaching tears the current browser down first, and that is irreversible:
    its tabs go, and on an ephemeral profile so do its cookies and storage. A
    speculative attach — probing 9222 to see whether anything is there, or a
    mistyped port — must not cost the caller the browser it already had. So the
    endpoint is checked before anything is destroyed.
    """
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
    except asyncio.TimeoutError:
        return f"nothing answered within {timeout:g}s"
    except OSError as e:
        return f"nothing is listening ({e.strerror or e})"

    try:
        writer.write(
            f"GET /json/version HTTP/1.1\r\nHost: {host}:{port}\r\n"
            "Connection: close\r\n\r\n".encode()
        )
        await writer.drain()
        head = await asyncio.wait_for(reader.read(4096), timeout=timeout)
    except (asyncio.TimeoutError, OSError):
        return "the port is open but did not answer a DevTools request"
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    if b"webSocketDebuggerUrl" not in head and b"Browser" not in head:
        return "something is listening on that port, but it is not Chrome DevTools"
    return ""


@tool(title="Attach to a running browser", destructive=True, idempotent=True)
async def use_running_browser(
    port: Annotated[
        int,
        Field(gt=0, le=65535, description=(
            "The remote debugging port Chrome was started with, e.g. 9222 for "
            "--remote-debugging-port=9222."
        )),
    ] = 9222,
    host: Annotated[
        str,
        Field(description=(
            "Host the browser is listening on. Leave at 127.0.0.1 unless you are "
            "attaching to a browser on another machine or in a container."
        )),
    ] = "127.0.0.1",
) -> str:
    """Drive a Chrome that is already running, instead of launching a new one.

    This is how you use a browser you are already signed into. Chrome locks its
    user-data-dir, so the profile holding your real logins cannot be opened a
    second time — attaching to the running instance is the only way in, and it
    saves rebuilding every login through the automation.

    The user starts Chrome themselves, once:

        chrome --remote-debugging-port=9222 --user-data-dir=/path/to/profile

    then this tool attaches to it. Every tool then acts on that browser and its
    real tabs.

    `--user-data-dir` is not optional, and it must not be Chrome's own default
    directory. Since Chrome 136 the port is refused there — Chrome starts
    normally, says nothing, and nothing ever listens, which is a confusing way
    to fail. So the everyday profile cannot be reached by adding the flag to
    it; it has to be a directory of its own, and a copy of an existing profile
    is accepted (`--profile-directory` then picks which profile inside it).

    SECURITY: that profile becomes part of the agent's reach. Whatever it is
    signed into — mail, bank, company systems — is reachable from here, because
    a cookie jar is all or nothing. Point this at a profile you are willing to
    expose, not your everyday one.

    While attached, close_browser and every profile switch only detach; they
    never close a browser they did not start. Return to a self-launched browser
    with use_temp_profile or use_profile.
    """
    global _connect_host, _connect_port, _connect_disabled

    # Check the target before touching the browser that is already running:
    # _stop_browser() below cannot be undone, and an attach that fails used to
    # leave the caller with a blank Chrome and no hint that anything was lost.
    why_not = await _probe_devtools_endpoint(host, int(port))
    if why_not:
        raise ToolFailure(
            f"No Chrome DevTools endpoint at {host}:{port} — {why_not}. "
            "Nothing was changed; the current browser is still open.\n"
            "Start Chrome with --remote-debugging-port and a --user-data-dir of "
            "its own: since Chrome 136 the port is silently refused when that is "
            "Chrome's own default directory."
        )

    await _stop_browser()
    _connect_host, _connect_port, _connect_disabled = host, int(port), False
    try:
        browser = await _get_browser()
    except Exception as e:
        _connect_host = _connect_port = None
        _connect_disabled = True
        # The bare connection error is true and useless: the common cause is a
        # Chrome that is running, was given the flag, and still opened no port.
        raise ToolFailure(
            f"Could not attach to the browser at {host}:{port}: {e}\n"
            "If Chrome is running and was started with --remote-debugging-port, the "
            "usual cause is --user-data-dir: since Chrome 136 the port is refused when "
            "it is Chrome's own default directory, and nothing reports that. Start "
            "Chrome with a directory of its own."
        )
    pages = await _format_pages()
    return (
        f"Attached to the browser running at {host}:{port}. "
        f"It has {len(browser.tabs)} tab(s); tools now act on this browser and it "
        f"stays open when the server stops.{pages}"
    )


@tool(title="Use temporary profile", destructive=True, idempotent=True)
async def use_temp_profile() -> str:
    """Switch back to a fresh ephemeral profile, created and deleted per session.

    This is the default. It leaves nothing behind on disk and lets many nodriver
    instances run concurrently without colliding on a profile directory.

    Restarts the browser and closes all open pages. The profile you are leaving
    is not deleted — a persistent one keeps its cookies for the next
    use_profile. Anything held in the outgoing temp profile is gone.
    """
    await _restart_browser_with(None, None)
    return "Switched to an ephemeral temp profile (auto-deleted after the session)."


@tool(title="Use persistent profile", destructive=True, idempotent=True)
async def use_profile(
    name: Annotated[
        str,
        Field(description=(
            "Name of an existing persistent profile, as shown by list_profiles. Pass "
            '"", "temp", "ephemeral" or "none" to switch back to an ephemeral profile.'
        )),
    ],
) -> str:
    """Switch the browser to a named persistent profile.

    Use it to pick up the cookies, logins and extensions stored in an earlier
    session. Startup defaults to a new tab; set_browser_flags(startup_mode=...)
    saves a different choice per profile. After an MCP server
    restart, select this same profile again to resume it.

    Restarts the browser and closes every open page. The profile has to exist
    already — create it first with create_profile. Only one browser may use a
    profile at a time; a second instance pointed at the same one fails to start.
    """
    if not name or name.strip().lower() in ("temp", "ephemeral", "none"):
        return await use_temp_profile()
    safe = _safe_profile_name(name)
    if not safe:
        raise ToolFailure("Invalid profile name.")
    path = os.path.join(_PROFILES_DIR, safe)
    if not os.path.isdir(path):
        raise ToolFailure(
            f"Profile '{safe}' does not exist. "
            f"Create it with create_profile(\"{safe}\") or see list_profiles()."
        )
    await _restart_browser_with(path, safe)
    return f"Switched to persistent profile '{safe}' ({path}). It starts on the next action."


@tool(title="Delete profile", destructive=True)
async def delete_profile(
    name: Annotated[
        str,
        Field(description="Name of the persistent profile to delete, as shown by list_profiles."),
    ],
) -> str:
    """Permanently delete a persistent Chrome profile directory.

    Irreversible: the profile's cookies, logins, history and installed
    extensions are removed from disk, with no undo.

    The active profile cannot be deleted — switch away with use_temp_profile
    first.
    """
    safe = _safe_profile_name(name)
    if not safe:
        raise ToolFailure("Invalid profile name.")
    if _selected_profile_name == safe:
        raise ToolFailure(f"'{safe}' is the active profile. Switch away first with use_temp_profile().")
    path = os.path.join(_PROFILES_DIR, safe)
    if not os.path.isdir(path):
        raise ToolFailure(f"Profile '{safe}' does not exist.")

    # Chrome releases a profile directory asynchronously, so deleting right
    # after switching away from it hits files that are still open. That is a
    # timing artefact, not a real refusal, so retry for a few seconds instead of
    # handing back a raw OS error the caller cannot act on.
    last: Exception | None = None
    for attempt in range(6):
        try:
            shutil.rmtree(path)
            return f"Deleted profile '{safe}'."
        except FileNotFoundError:
            return f"Deleted profile '{safe}'."
        except OSError as e:
            last = e
            await asyncio.sleep(0.5 * (attempt + 1))
    return (
        f"Could not delete profile '{safe}': files inside it are still open "
        f"({last}). A browser using it is most likely still shutting down — wait "
        "a moment and try again, or run close_browser first."
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

# A temp profile whose owning process is gone is only swept once it is also this
# old, which blunts PID reuse: a recycled PID within the window makes the sweep
# skip, never delete.
_STALE_PROFILE_AGE_S = 2 * 60 * 60

# One small file per live temp profile, so concurrent servers never contend over
# a shared index and a crash cannot corrupt one.
_PROFILE_CLAIMS_DIR = os.path.join(_STATE_DIR, "temp-profiles")


def _pid_alive(pid: int) -> bool:
    """Whether a process with this id is running.

    os.kill(pid, 0) is the usual trick and is wrong on Windows, where os.kill
    ignores the signal and calls TerminateProcess — asking "are you alive"
    would kill the process being asked.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True  # cannot tell; treat as alive and leave the profile be
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # someone else's process, so certainly not ours to delete
    except OSError:
        return False
    return True


def _claim_path(profile_dir: str) -> str:
    import hashlib

    digest = hashlib.sha256(os.path.abspath(profile_dir).encode("utf-8")).hexdigest()
    return os.path.join(_PROFILE_CLAIMS_DIR, f"{digest[:32]}.json")


def _claim_temp_profile(profile_dir: str) -> None:
    """Record that this process owns this throwaway profile."""
    try:
        os.makedirs(_PROFILE_CLAIMS_DIR, exist_ok=True)
        with open(_claim_path(profile_dir), "w", encoding="utf-8") as fh:
            json.dump({"path": profile_dir, "pid": os.getpid(), "created": time.time()}, fh)
    except OSError:
        logger.debug("could not record the temp profile claim", exc_info=True)


def _release_temp_profile(profile_dir: str) -> None:
    try:
        os.remove(_claim_path(profile_dir))
    except OSError:
        pass


def sweep_stale_temp_profiles(max_age_s: int = _STALE_PROFILE_AGE_S) -> int:
    """Delete temp profiles whose owning process is gone. Returns how many went.

    When the server is killed instead of asked to exit, nothing in-process runs:
    Chrome is orphaned and its profile stays in the temp directory. Nothing can
    clean that up afterwards except a sweep at the next start, which is why this
    exists despite _close_browser_and_profile handling every orderly shutdown.

    It only ever removes a profile this server family created and recorded, and
    only once the process that recorded it is gone. An earlier version instead
    swept anything in the temp directory named `uc_*` that was old enough,
    relying on a rename failing to protect a profile still in use. That guard
    only exists on Windows: POSIX renames a directory happily while its files
    are open, so on Linux and macOS a browser left running for a couple of hours
    would have had its live profile — cookies, logins, localStorage — deleted
    underneath it. Owning a claim is checkable; guessing from a filename is not.
    """
    removed = 0
    try:
        claims = os.listdir(_PROFILE_CLAIMS_DIR)
    except OSError:
        return 0
    cutoff = time.time() - max_age_s
    for entry in claims:
        claim_file = os.path.join(_PROFILE_CLAIMS_DIR, entry)
        try:
            with open(claim_file, encoding="utf-8") as fh:
                claim = json.load(fh)
            path = str(claim["path"])
            pid = int(claim["pid"])
            created = float(claim.get("created", 0))
        except (OSError, ValueError, KeyError, TypeError):
            # Unreadable claim: drop the note, never guess at a directory.
            try:
                os.remove(claim_file)
            except OSError:
                pass
            continue
        if not os.path.isdir(path):
            # Directory already gone; the note protects nothing and is noise.
            try:
                os.remove(claim_file)
            except OSError:
                pass
            continue
        if _pid_alive(pid) or created > cutoff:
            continue
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.exists(path):
                removed += 1
        try:
            os.remove(claim_file)
        except OSError:
            pass
    if removed:
        logger.info("removed %d abandoned temp profile(s)", removed)
    return removed


async def _serve_stdio() -> None:
    """Serve until the client closes stdin, then shut the browser down properly.

    The teardown has to happen in this loop, not after it. Doing it from a
    second asyncio.run would try to close websockets belonging to a loop that
    is already gone, which fails and leaves Chrome running — and without it the
    only cleanup left is nodriver's atexit handler, the unreliable path this
    exists to replace.
    """
    try:
        await mcp.run_stdio_async()
    finally:
        try:
            await _stop_browser()
        except Exception:
            logger.debug("closing the browser on exit failed", exc_info=True)


def main():
    """Run the MCP server via stdio transport."""
    import anyio

    # Skipped in a worker: the routing layer sweeps once for all of them, and a
    # dozen workers racing over the same directories would be pointless.
    if not os.environ.get("NODRIVER_BROWSER_NAME"):
        try:
            sweep_stale_temp_profiles()
        except Exception:
            logger.debug("temp profile sweep failed", exc_info=True)
    anyio.run(_serve_stdio)


if __name__ == "__main__":
    main()
