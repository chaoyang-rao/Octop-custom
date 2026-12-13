"""Desktop Chrome DevTools connector with one managed session per Octop user."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

from octop.i18n import tr
from octop.infra.utils.paths import PathLayout

logger = logging.getLogger(__name__)

KIND = "chrome-devtools"
_MINIMUM_CHROME = 149
_MCP_ENTRY = "mcp/out/Default/gen/src/bin/chrome-devtools-mcp.js"
_CHROME_RELEASES = (
    "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions.json"
)
_VERSION = re.compile(r"(\d+)\.\d+\.\d+\.\d+")
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")
_TOOL_PARAMS = {
    "list_pages": (),
    "new_page": ("url",),
    "navigate_page": ("pageId", "type", "url"),
    "take_snapshot": ("pageId",),
    "take_screenshot": ("pageId",),
    "click": ("pageId", "uid", "dblClick"),
    "fill": ("pageId", "uid", "value"),
    "press_key": ("pageId", "key"),
}
WRITE_TOOLS = ("click", "fill", "press_key")

_install_lock = asyncio.Lock()


def desktop_available() -> bool:
    """The packaged service is only available inside the native desktop client."""
    return (
        os.environ.get("OCTOP_DESKTOP") == "1"
        and os.environ.get("OCTOP_CUSTOM_BUILD") == "1"
        and _chrome_platform() is not None
    )


def _chrome_platform() -> str | None:
    machine = platform.machine().lower()
    return {
        ("darwin", "arm64"): "mac-arm64",
        ("darwin", "x86_64"): "mac-x64",
        ("win32", "amd64"): "win64",
        ("win32", "x86_64"): "win64",
    }.get((sys.platform, machine))


def _runtime() -> Path:
    return Path(sys.executable).parent / "chrome-devtools"


def _node() -> Path:
    return _runtime() / ("node.exe" if sys.platform == "win32" else "node")


def _browser_root() -> Path:
    return PathLayout.from_env().root / "chrome-for-testing"


def _managed_executable(directory: Path, target: str) -> Path:
    if target.startswith("mac"):
        return directory / "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
    return directory / "chrome.exe"


def _system_chrome() -> list[Path]:
    if sys.platform == "darwin":
        return [
            parent / "Google Chrome.app/Contents/MacOS/Google Chrome"
            for parent in (Path("/Applications"), Path.home() / "Applications")
        ]
    return [
        Path(root) / "Google/Chrome/Application/chrome.exe"
        for key in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")
        if (root := os.environ.get(key))
    ]


def _system_version(path: Path) -> str:
    try:
        if sys.platform == "darwin":
            with (path.parents[1] / "Info.plist").open("rb") as manifest:
                return str(plistlib.load(manifest).get("CFBundleShortVersionString", ""))
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Diagnostics.FileVersionInfo]::GetVersionInfo($env:OCTOP_CHROME_EXE).ProductVersion",
            ],
            env={**os.environ, "OCTOP_CHROME_EXE": str(path)},
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def _compatible(version: str) -> bool:
    match = _VERSION.fullmatch(version)
    return bool(match and int(match.group(1)) >= _MINIMUM_CHROME)


def _chrome() -> tuple[Path, str, str] | None:
    target = _chrome_platform()
    if target is None:
        return None
    for path in _system_chrome():
        if path.is_file() and _compatible(version := _system_version(path)):
            return path, version, "system"
    root = _browser_root()
    if not root.is_dir():
        return None
    versions = sorted(
        (p for p in root.iterdir() if _compatible(p.name)),
        key=lambda p: tuple(map(int, p.name.split("."))),
        reverse=True,
    )
    for directory in versions:
        path = _managed_executable(directory, target)
        if path.is_file():
            return path, directory.name, "octop"
    return None


def status() -> dict[str, Any]:
    enabled = desktop_available()
    chrome = _chrome() if enabled else None
    return {
        "desktop": enabled,
        "runtime_ready": enabled and _node().is_file() and (_runtime() / _MCP_ENTRY).is_file(),
        "chrome_version": chrome[1] if chrome else None,
        "chrome_source": chrome[2] if chrome else None,
    }


def _extract_chrome(archive: Path, staging: Path, prefix: str) -> None:
    # Extract only the expected vendor directory. Create macOS framework links last
    # so a linked parent can never redirect file writes outside staging.
    links: list[tuple[Path, str]] = []
    seen: set[str] = set()
    with zipfile.ZipFile(archive) as bundle:
        for item in bundle.infolist():
            name = item.orig_filename.rstrip("/")
            parts = name.split("/")
            if (
                parts[0] != prefix
                or any(part in ("", ".", "..") or ":" in part for part in parts)
                or "\\" in name
                or "\x00" in name
                or name in seen
            ):
                raise ValueError("Invalid Chrome archive member")
            seen.add(name)
            destination = staging.joinpath(*parts[1:])
            mode = item.external_attr >> 16
            if item.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                if stat.S_ISLNK(mode):
                    relative = bundle.read(item).decode("utf-8")
                    link = PurePosixPath(relative)
                    if (
                        sys.platform != "darwin"
                        or link.is_absolute()
                        or "\\" in relative
                        or not (destination.parent / relative).resolve().is_relative_to(staging)
                    ):
                        raise ValueError("Invalid Chrome archive symlink")
                    links.append((destination, relative))
                    continue
                with bundle.open(item) as source, destination.open("xb") as output:
                    shutil.copyfileobj(source, output)
                if mode & 0o111:
                    destination.chmod(0o755)
        for destination, relative in links:
            destination.symlink_to(relative)


def _install_chrome() -> None:
    target = _chrome_platform()
    if not desktop_available() or target is None:
        raise ValueError(tr("connectors.chrome.desktop_required"))
    if _chrome():
        return
    with urllib.request.urlopen(_CHROME_RELEASES, timeout=20) as response:  # noqa: S310
        version = str(json.load(response)["channels"]["Stable"]["version"])
    if not _compatible(version):
        raise ValueError("Google did not report a supported Chrome version")

    root = _browser_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    release = root / version
    with tempfile.TemporaryDirectory(prefix="install-", dir=root) as temp:
        folder = Path(temp)
        archive, content = folder / "chrome.zip", folder / "chrome"
        url = (
            f"https://storage.googleapis.com/chrome-for-testing-public/{version}/"
            f"{target}/chrome-{target}.zip"
        )
        with urllib.request.urlopen(url, timeout=60) as response, archive.open("wb") as output:  # noqa: S310
            if urlsplit(response.geturl()).hostname != "storage.googleapis.com":
                raise ValueError("Unexpected Chrome download host")
            remaining = 500 * 1024 * 1024
            while chunk := response.read(1024 * 1024):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("Chrome archive exceeds the download limit")
                output.write(chunk)
        _extract_chrome(archive, content, f"chrome-{target}")
        if not _managed_executable(content, target).is_file():
            raise ValueError("Chrome executable is missing from the installation")
        content.rename(release)


async def install_chrome() -> dict[str, Any]:
    async with _install_lock:
        task = asyncio.create_task(asyncio.to_thread(_install_chrome))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Keep the installation lock until the worker releases the staging directory.
            await asyncio.gather(task, return_exceptions=True)
            raise
    return await asyncio.to_thread(status)


def normalize_domains(value: str) -> tuple[str, ...]:
    domains = tuple(dict.fromkeys(s.lower() for s in re.split(r"[,，\s]+", value.strip()) if s))
    if not domains or len(domains) > 20 or any(not _DOMAIN.fullmatch(host) for host in domains):
        raise ValueError(tr("connectors.chrome.invalid_domains"))
    return domains


def _allowed_url(value: Any, domains: tuple[str, ...]) -> bool:
    try:
        parsed = urlsplit(str(value))
        return (
            parsed.scheme == "https"
            and parsed.hostname in domains
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
            and not any(c in str(value) for c in "\\\r\n\x00")
        )
    except ValueError:
        return False


_WEB_REQUEST = re.compile(
    r"chrome|浏览器|网页|打开|访问|浏览|点开|点击|填写|提交|编辑|修改|替换|查看|登录|进入|启动|"
    r"\b(?:open|visit|navigate|browse|browser|click|fill|edit|replace|view)\b",
    re.IGNORECASE,
)
_EXPLICIT_BROWSER = re.compile(r"chrome|浏览器|网页|\bbrowser\b", re.IGNORECASE)
_NO_BROWSER = re.compile(
    r"(?:不要|不用|别|禁止)\s*(?:打开|访问|使用浏览器|用浏览器|用\s*chrome|浏览网页)|"
    r"\b(?:do not|don.t|never)\s+(?:open|visit|use the browser)\b",
    re.IGNORECASE,
)
_OPEN_BROWSER = re.compile(r"打开|启动|使用|用|访问|\b(?:open|launch|use|visit)\b", re.IGNORECASE)
_BROWSER_FOLLOW_UP = re.compile(
    r"^(?:请|帮我|麻烦你)?\s*(?:"
    r"(?:重新再?|再次|再|重)\s*(?:打开|访问|加载|刷新|试)"
    r"|(?:打开|访问|刷新|看)\s*(?:刚才|上次|上一)[^。！？!?]{0,15}"
    r"|继续\s*(?:打开|浏览|操作|查看|访问)"
    r"|(?:reopen|reload|retry|open again|try again)\b)",
    re.IGNORECASE,
)
_OTHER_BROWSER = re.compile(r"远程浏览器|旧浏览器|browser_use", re.IGNORECASE)
_FEISHU_PAGE = re.compile(r"(?:打开|登录|访问|进入)\s*(?:企业|公司)?飞书")
_LINK = re.compile(r"https://[^\s<>\"'，。；！？（）【】、]+", re.IGNORECASE)


def continues_browser_request(text: str) -> bool:
    """Recognize a short follow-up without switching the selected browser."""
    return bool(
        _BROWSER_FOLLOW_UP.search(text.strip())
        and not _LINK.search(text)
        and not _NO_BROWSER.search(text)
        and not _OTHER_BROWSER.search(text)
    )


def previous_turn_used_browser(messages: list[str], server_name: str) -> bool:
    """Look for an explicit selection or a Chrome tool call in the prior turn."""
    for raw in messages:
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        payload = message.get("data", message)
        if not isinstance(payload, dict):
            continue
        extra = payload.get("additional_kwargs") or {}
        composer = extra.get("octop_composer_context") or {}
        if server_name in (composer.get("connectors") or []):
            return True
        if any(
            str(call.get("name") or "").startswith(f"{server_name}_")
            for call in (payload.get("tool_calls") or [])
            if isinstance(call, dict)
        ):
            return True
    return False


def requests_browser(text: str, domains: tuple[str, ...]) -> bool:
    """Enable a private connector only for an intentional browser request."""
    if (
        not domains
        or not _WEB_REQUEST.search(text)
        or _NO_BROWSER.search(text)
        or _OTHER_BROWSER.search(text)
    ):
        return False
    urls = _LINK.findall(text)
    if urls:
        return any(_allowed_url(url.rstrip(")].,;!?"), domains) for url in urls)
    explicit = _EXPLICIT_BROWSER.search(text) and _OPEN_BROWSER.search(text)
    feishu_page = domains[0].endswith(".feishu.cn") and _FEISHU_PAGE.search(text)
    return bool(explicit or feishu_page)


@dataclass
class _Session:
    domains: tuple[str, ...]
    ready: asyncio.Future[ClientSession]
    task: asyncio.Task[None]
    idle: asyncio.TimerHandle
    login_tasks: set[asyncio.Task[None]] = field(default_factory=set)


class ChromeDevTools:
    """Owns the upstream stdio connection and its browser on the desktop backend."""

    def __init__(self) -> None:
        self._sessions: dict[int, _Session] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    async def close(self) -> None:
        await asyncio.gather(*(self.stop(user_id) for user_id in list(self._sessions)))

    async def stop(self, user_id: int) -> None:
        async with self._locks.setdefault(user_id, asyncio.Lock()):
            await self._stop(user_id)

    async def _stop(self, user_id: int) -> None:
        entry = self._sessions.pop(user_id, None)
        if entry is not None:
            entry.idle.cancel()
            for task in entry.login_tasks:
                task.cancel()
            entry.task.cancel()
            await asyncio.gather(entry.task, *entry.login_tasks, return_exceptions=True)

    async def _serve(
        self, params: StdioServerParameters, ready: asyncio.Future[ClientSession]
    ) -> None:
        try:
            async with (
                stdio_client(params) as (reader, writer),
                ClientSession(
                    reader, writer, read_timeout_seconds=timedelta(seconds=40)
                ) as session,
            ):
                await session.initialize()
                ready.set_result(session)
                await asyncio.Future()
        except Exception as error:
            if not ready.done():
                ready.set_exception(error)

    def _schedule_idle(self, user_id: int) -> asyncio.TimerHandle:
        def dispose() -> None:
            asyncio.create_task(self.stop(user_id))

        return asyncio.get_running_loop().call_later(1800, dispose)

    @staticmethod
    async def _blank_tab(session: ClientSession) -> int:
        blank = await session.call_tool("new_page", {"url": "about:blank"})
        pages = "\n".join(block.text for block in blank.content if block.type == "text")
        selected = re.search(r"(?m)^\s*(\d+):[^\n]*\[selected\]", pages)
        if blank.isError or selected is None:
            raise ValueError(tr("connectors.chrome.login_tab_failed"))
        return int(selected.group(1))

    @staticmethod
    async def _navigate(session: ClientSession, page_id: int, url: str) -> CallToolResult:
        # In-place navigation leaves the tab open on timeout so a slow login may finish.
        return await session.call_tool(
            "navigate_page",
            {"pageId": page_id, "type": "url", "url": url, "timeout": 30_000},
        )

    async def _load_login_tab(
        self, user_id: int, session: ClientSession, page_id: int, url: str
    ) -> None:
        async with self._locks[user_id]:
            try:
                await self._navigate(session, page_id, url)
            except Exception as exc:
                logger.warning("Chrome login page load failed: %s", type(exc).__name__)

    async def open_login(self, user_id: int, domains: tuple[str, ...]) -> None:
        """Open the sign-in window promptly; let Chrome finish loading in the background."""
        async with self._locks.setdefault(user_id, asyncio.Lock()):
            session = await self._session(user_id, domains)
            page_id = await self._blank_tab(session)
            entry = self._sessions[user_id]
            task = asyncio.create_task(
                self._load_login_tab(user_id, session, page_id, f"https://{domains[0]}/")
            )
            entry.login_tasks.add(task)
            task.add_done_callback(entry.login_tasks.discard)

    async def _session(self, user_id: int, domains: tuple[str, ...]) -> ClientSession:
        entry = self._sessions.get(user_id)
        if entry is not None and (entry.domains != domains or entry.task.done()):
            await self._stop(user_id)
            entry = None
        if entry is None:
            if not desktop_available():
                raise ValueError(tr("connectors.chrome.desktop_required"))
            chrome = await asyncio.to_thread(_chrome)
            if chrome is None:
                raise ValueError(tr("connectors.chrome.missing_chrome"))
            node, script = _node(), _runtime() / _MCP_ENTRY
            if not node.is_file() or not script.is_file():
                raise ValueError(tr("connectors.chrome.missing_runtime"))
            profile = PathLayout.from_env().root / "chrome-devtools-profiles" / str(user_id)
            profile.mkdir(mode=0o700, parents=True, exist_ok=True)
            params = StdioServerParameters(
                command=str(node),
                cwd=str(_runtime()),
                args=[
                    str(script),
                    f"--executablePath={chrome[0]}",
                    f"--userDataDir={profile}",
                    "--no-usage-statistics",
                    "--no-javascript-evaluation",
                    "--no-category-performance",
                    "--no-category-network",
                    "--no-category-memory",
                    "--allowedUrlPattern",
                    *(f"https://{host}/*" for host in domains),
                ],
                env={"CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS": "1"},
            )
            ready: asyncio.Future[ClientSession] = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(self._serve(params, ready))
            entry = _Session(domains, ready, task, self._schedule_idle(user_id))
            self._sessions[user_id] = entry
        entry.idle.cancel()
        entry.idle = self._schedule_idle(user_id)
        return await asyncio.wait_for(asyncio.shield(entry.ready), timeout=15)

    async def tools(
        self, user_id: int, domains: tuple[str, ...], method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if method == "tools/call":
            if not isinstance(name, str) or name not in _TOOL_PARAMS:
                raise ValueError(tr("connectors.chrome.tool_unavailable"))
            if not isinstance(arguments, dict) or arguments.keys() - set(_TOOL_PARAMS[name]):
                raise ValueError(tr("connectors.chrome.invalid_args"))
            navigation_type = arguments.get("type")
            if name == "navigate_page" and navigation_type not in ("url", "reload"):
                raise ValueError(tr("connectors.chrome.invalid_navigation"))
            loads_url = name == "new_page" or (name == "navigate_page" and navigation_type == "url")
            if loads_url and not _allowed_url(arguments.get("url"), domains):
                raise ValueError(tr("connectors.chrome.site_denied"))
        async with self._locks.setdefault(user_id, asyncio.Lock()):
            try:
                session = await self._session(user_id, domains)
                if method == "tools/list":
                    catalog = (await session.list_tools()).tools
                    return {
                        "tools": [
                            {
                                **item.model_dump(mode="json", exclude_none=True),
                                "inputSchema": {
                                    **item.inputSchema,
                                    "properties": {
                                        k: v
                                        for k, v in item.inputSchema.get("properties", {}).items()
                                        if k in _TOOL_PARAMS[item.name]
                                    },
                                    "additionalProperties": False,
                                },
                            }
                            for item in catalog
                            if item.name in _TOOL_PARAMS
                        ]
                    }
                if name == "new_page":
                    page_id = await self._blank_tab(session)
                    result = await self._navigate(session, page_id, arguments["url"])
                else:
                    if name == "navigate_page":
                        arguments = {**arguments, "timeout": 30_000}
                    result = await session.call_tool(str(name), arguments)
                return result.model_dump(mode="json", exclude_none=True)
            except Exception:
                await self._stop(user_id)
                raise
