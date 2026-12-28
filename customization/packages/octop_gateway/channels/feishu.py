"""Feishu (Lark) channel implementation via lark-oapi SDK.

Connects to Feishu using WebSocket for receiving messages and REST API for
sending. Supports text, images, and file messages in both DM and group chats.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import inspect
import json
import logging
import queue
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from dataclasses import dataclass, field
from types import FunctionType, MethodType
from typing import Any
from urllib.parse import quote

import aiohttp

from octop_gateway.channel import BaseChannel, ChannelConfig, MessageProcessor
from octop_gateway.channels.feishu_meetings import FeishuMeetingRuntime, meeting_open_id
from octop_gateway.channels.feishu_shared_meetings import (
    MEETING_MINUTES_ACTION,
    SharedMeetingOptions,
    SharedMeetings,
)
from octop_gateway.channels.feishu_transcripts import meeting_topic
from octop_gateway.models import (
    AudioContent,
    ChannelSubject,
    ContentPart,
    FileContent,
    ImageContent,
    InboundMessage,
    TextContent,
)
from octop_gateway.push_routing import alias_subject_fields

logger = logging.getLogger(__name__)

# Feishu API base URL
_API_BASE = "https://open.feishu.cn/open-apis"

# Maximum number of message IDs to track for deduplication
_DEDUP_MAX_SIZE = 2000

# Token refresh interval (1.5 hours, token valid for 2 hours)
_TOKEN_REFRESH_INTERVAL = 5400

# Feishu card callbacks must ACK within 3s; keep DB work off the WS thread.
_BRIEF_CARD_ACTION_FALLBACK_WAIT_SECONDS = 0.5

PROACTIVE_CARD_ACTION_KIND = "proactive_card_action"
PROACTIVE_CARD_ACTIONS = frozenset(
    {
        "proactive_expand",
        "proactive_done",
        "proactive_mute_category",
        "proactive_mute_source",
        "proactive_accept_source",
        "proactive_memory_keep",
        "proactive_memory_disable",
        "proactive_onboarding_confirm",
    }
)
_PROACTIVE_TERMINAL_STATUSES = frozenset(
    {
        "done",
        "muted_category",
        "muted_source",
        "dismissed",
        "accepted",
        "accepted_source",
        "memory_kept",
        "memory_disabled",
    }
)
_PROACTIVE_SKIP_STATES = frozenset({"invalid", "stale", "repeated", "rejected"})
_PROACTIVE_CARD_MAX_WORKERS = 4
_PROACTIVE_CARD_QUEUE_MAXSIZE = 64

# WebSocket health: detect dead threads / stuck reconnects and hard-restart.
_WS_WATCHDOG_INTERVAL = 30.0
_WS_RECONNECT_STALE_SECONDS = 180.0
# No message/reconnect activity for this long while the thread looks "fine"
# usually means the SDK receive loop died without firing reconnect hooks.
_WS_ACTIVITY_STALE_SECONDS = 3600.0
_WS_RESTART_BACKOFF_SECONDS = 5.0
_WS_THREAD_JOIN_TIMEOUT = 10.0


@dataclass
class FeishuConfig(ChannelConfig):
    """Configuration for the Feishu channel.

    Attributes:
        app_id: Feishu application ID.
        app_secret: Feishu application secret.
        verification_token: Webhook verification token (for HTTP event callbacks).
        encrypt_key: Event encryption key (for HTTP event callbacks).
        channel_id: Optional explicit channel ID; auto-generated UUID if omitted.
        tenant_id: Optional tenant identifier for multi-tenant deployments.
    """

    app_id: str = ""
    app_secret: str = ""
    verification_token: str = ""
    encrypt_key: str = ""
    minutes_people: list[dict[str, Any]] = field(default_factory=list, repr=False)
    shared_list_buttons: bool = False

    required_credentials = ("app_id", "app_secret")


class FeishuChannel(BaseChannel):
    """Feishu/Lark messaging channel.

    Receives messages via lark-oapi WebSocket client and sends responses
    through the Feishu REST API. Handles token lifecycle, message dedup,
    and media upload/download.
    """

    channel_type = "feishu"

    def __init__(
        self,
        processor: MessageProcessor,
        config: FeishuConfig,
        *,
        channel_id: str | None = None,
        tenant_id: str | None = None,
        debounce_seconds: float = 0.0,
        constraints: Any = None,
        shared_meeting_options: SharedMeetingOptions | None = None,
        onboarding_dm_guard: Callable[[str, str, str], bool] | None = None,
        onboarding_ws_ready: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            processor,
            channel_id=channel_id,
            tenant_id=tenant_id,
            debounce_seconds=debounce_seconds,
            constraints=constraints,
            config=config,
        )
        self._config = config
        self._onboarding_dm_guard = onboarding_dm_guard
        self._onboarding_ws_ready = onboarding_ws_ready
        self._onboarding_ws_connected = False
        self._tenant_token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()
        self._ws_thread: threading.Thread | None = None
        self._ws_shutdown: Future[None] | None = None
        self._ws_watchdog_task: asyncio.Task[None] | None = None
        self._ws_restart_lock = asyncio.Lock()
        self._ws_reconnecting_since: float | None = None
        self._last_ws_activity_at: float = 0.0
        self._ws_orphan_threads: list[threading.Thread] = []
        self._running = False
        self._main_loop: asyncio.AbstractEventLoop | None = None
        # WebSocket connection session ID (generated on each connect/reconnect)
        self._ws_session_id: str | None = None
        # Bot open_id used for group @mention activation (group_context)
        self._bot_open_id: str | None = None
        self._bot_name = ""
        # Deduplication: ordered dict acting as bounded LRU set
        self._seen_message_ids: OrderedDict[str, float] = OrderedDict()
        self._meeting_invite_tasks: set[asyncio.Task[None]] = set()
        self._meetings = FeishuMeetingRuntime(self)
        self._shared_meetings = (
            SharedMeetings(self, shared_meeting_options) if shared_meeting_options else None
        )
        self._card_action_handler: Any = None
        self._proactive_card_handler: Any = None
        self._proactive_card_lock = threading.Lock()
        self._proactive_generation = 0
        self._proactive_workers_stop = threading.Event()
        self._proactive_card_queue: queue.Queue[Any] = queue.Queue(
            maxsize=_PROACTIVE_CARD_QUEUE_MAXSIZE
        )
        self._proactive_card_workers: list[threading.Thread] = []
        self._seen_proactive_events: OrderedDict[str, float] = OrderedDict()
        self._proactive_card_contexts: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._proactive_msg_state: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._proactive_pending_patches: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
        self._proactive_patching_msgs: dict[str, object] = {}
        self._async_patch_pending: dict[str, tuple[dict[str, Any], int | None]] = {}
        self._async_patch_tasks: dict[str, asyncio.Task[None]] = {}

    # =========================================================================
    # Lifecycle
    # =========================================================================

    async def start(self) -> None:
        """Start the Feishu channel: refresh token and connect WebSocket."""
        self._running = True
        self._main_loop = asyncio.get_running_loop()
        self._ensure_proactive_card_workers()
        await self._refresh_token()
        await self._ensure_bot_open_id()
        await self._start_ws_client()
        self._ws_watchdog_task = asyncio.create_task(
            self._ws_watchdog_loop(),
            name=f"feishu-ws-watchdog-{self.channel_id}",
        )
        logger.info("FeishuChannel started (app_id=%s)", self._config.app_id)

    @property
    def onboarding_connected(self) -> bool:
        return self._running and self._onboarding_ws_connected

    @property
    def onboarding_connecting(self) -> bool:
        return bool(self._running and self._ws_thread and self._ws_thread.is_alive())

    async def send_onboarding_card(
        self,
        recipient: str,
        card: dict[str, Any],
        *,
        delivery_key: str,
    ) -> str:
        result = await self._send_message(
            recipient,
            "open_id",
            "interactive",
            json.dumps(card, ensure_ascii=False),
            delivery_key=delivery_key,
        )
        return str((result.get("data") or result).get("message_id") or "")

    async def stop(self) -> None:
        """Stop the Feishu channel: disconnect and cleanup."""
        self._running = False
        self._stop_proactive_card_workers()
        self._async_patch_pending.clear()
        patch_tasks = list(self._async_patch_tasks.values())
        self._async_patch_tasks.clear()
        for task in patch_tasks:
            task.cancel()
        if patch_tasks:
            await asyncio.gather(*patch_tasks, return_exceptions=True)
        await self._cancel_watchdog()
        await self._stop_ws_client(force=True)
        tasks = list(self._meeting_invite_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._meeting_invite_tasks.clear()
        await self._meetings.stop()
        await self._close_http()
        logger.info("FeishuChannel stopped")

    async def _ensure_bot_open_id(self) -> str | None:
        """Resolve and cache this bot's open_id via ``/bot/v3/info``."""
        if self._bot_open_id:
            return self._bot_open_id
        try:
            http = await self._ensure_http()
            headers = await self._get_auth_headers()
            async with http.get(f"{_API_BASE}/bot/v3/info", headers=headers) as resp:
                data = await resp.json()
            if data.get("code") != 0:
                logger.warning("Feishu bot info failed: %s", data.get("msg", "unknown"))
                return None
            open_id = str((data.get("bot") or {}).get("open_id") or "").strip()
            self._bot_name = str((data.get("bot") or {}).get("app_name") or "").strip()
            if open_id:
                self._bot_open_id = open_id
                logger.info("Feishu bot open_id resolved: %s", open_id[:12])
            return self._bot_open_id
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
            logger.warning("Failed to resolve Feishu bot open_id", exc_info=True)
            return None

    # =========================================================================
    # Token Management
    # =========================================================================

    async def _refresh_token(self) -> str:
        """Obtain or refresh the tenant_access_token.

        Returns the current valid token. Thread-safe via asyncio lock.
        """
        async with self._token_lock:
            now = time.time()
            if self._tenant_token and now < self._token_expires_at:
                return self._tenant_token

            http = await self._ensure_http()
            url = f"{_API_BASE}/auth/v3/tenant_access_token/internal"
            payload = {
                "app_id": self._config.app_id,
                "app_secret": self._config.app_secret,
            }

            try:
                async with http.post(url, json=payload) as resp:
                    data = await resp.json()
                    if data.get("code") != 0:
                        if self._onboarding_dm_guard is not None:
                            raise RuntimeError("Feishu application credentials were rejected")
                        raise RuntimeError(
                            f"Feishu token refresh failed: {data.get('msg', 'unknown error')}"
                        )
                    self._tenant_token = data["tenant_access_token"]
                    expire = data.get("expire", 7200)
                    # Refresh slightly before actual expiry
                    self._token_expires_at = now + min(expire - 300, _TOKEN_REFRESH_INTERVAL)
                    logger.debug("Feishu tenant token refreshed, expires in %ds", expire)
                    return self._tenant_token
            except (
                aiohttp.ClientError,
                TimeoutError,
                json.JSONDecodeError,
                UnicodeDecodeError,
                KeyError,
                RuntimeError,
            ):
                if self._onboarding_dm_guard is not None:
                    logger.warning("Failed to refresh personal Feishu tenant token")
                    raise RuntimeError("Feishu application credentials are unavailable") from None
                logger.exception("Failed to refresh Feishu tenant token")
                raise

    async def _get_auth_headers(self) -> dict[str, str]:
        """Get authorization headers with a valid token."""
        token = await self._refresh_token()
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }

    # =========================================================================
    # WebSocket Client (lark-oapi)
    # =========================================================================

    async def _start_ws_client(self) -> None:
        """Build the dispatcher and start a new, independently owned connection."""
        import lark_oapi as lark

        shutdown: Future[None] = Future()
        self._ws_shutdown = shutdown
        self._ws_session_id = str(uuid.uuid4())
        self._ws_reconnecting_since = None
        self._mark_ws_activity()

        def guarded(callback: Callable[..., Any]) -> Callable[..., Any]:
            def dispatch(*args: Any) -> Any:
                if self._running and self._ws_shutdown is shutdown and not shutdown.done():
                    return callback(*args)
                return None

            return dispatch

        event_handler = (
            lark.EventDispatcherHandler.builder(
                self._config.encrypt_key or "",
                self._config.verification_token or "",
            )
            .register_p2_im_message_receive_v1(guarded(self._on_message_event))
            .register_p2_customized_event(
                "vc.bot.meeting_invited_v1", guarded(self._on_meeting_invited_event)
            )
            .register_p2_customized_event(
                "vc.bot.meeting_ended_v1", guarded(self._on_meeting_ended_event)
            )
            .register_p2_card_action_trigger(guarded(self._on_card_action_trigger))
            .build()
        )
        logger.info("Feishu event handlers enabled (channel=%s)", self.channel_id)

        self._ws_thread = threading.Thread(
            target=self._run_ws_thread,
            args=(
                event_handler,
                shutdown,
                guarded(self._on_ws_reconnecting),
                guarded(self._on_ws_reconnected),
            ),
            daemon=True,
            name=f"feishu-ws-{self.channel_id[:8]}",
        )
        self._ws_thread.start()
        logger.info(
            "Feishu WebSocket client connecting (daemon thread, session=%s)", self._ws_session_id
        )

    def _run_ws_thread(
        self,
        event_handler: Any,
        shutdown: Future[None],
        on_reconnecting: Callable[[], Any],
        on_reconnected: Callable[[], Any],
    ) -> None:
        try:
            asyncio.run(self._serve_ws(event_handler, shutdown, on_reconnecting, on_reconnected))
        except Exception:  # pylint: disable=broad-except
            logger.exception("Feishu WebSocket thread failed")

    async def _serve_ws(
        self,
        event_handler: Any,
        shutdown: Future[None],
        on_reconnecting: Callable[[], Any],
        on_reconnected: Callable[[], Any],
    ) -> None:
        import lark_oapi as lark
        from lark_oapi.ws.exception import ClientException

        if shutdown.done():
            return
        # The SDK constructor also starts an asyncio cache task. Construct and
        # destroy the client on its WS loop so the cache and socket share ownership.
        client = lark.ws.Client(
            self._config.app_id,
            self._config.app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
        )
        loop = asyncio.get_running_loop()
        # lark-oapi 1.7.3 schedules receive and dispatch tasks through a
        # module global. Bind those two methods to private globals on this client
        # so the SDK still owns handshake, frame handling and reconnect policy.
        for name in ("_connect", "_receive_message_loop"):
            function = getattr(client, name).__func__
            local_function = FunctionType(
                function.__code__,
                {**function.__globals__, "loop": loop},
                name,
                function.__defaults__,
                function.__closure__,
            )
            local_function.__kwdefaults__ = function.__kwdefaults__
            setattr(client, name, MethodType(local_function, client))

        client.on_reconnecting = on_reconnecting
        client.on_reconnected = on_reconnected

        async def connect_and_ping() -> None:
            try:
                await client._connect()
            except ClientException:
                raise
            except Exception:
                await client._disconnect()
                if not client._auto_reconnect:
                    raise
                await client._reconnect()
            self._mark_onboarding_connected()
            await client._ping_loop()

        connection = asyncio.create_task(connect_and_ping())
        stopped = asyncio.wrap_future(shutdown)
        try:
            done, _ = await asyncio.wait((connection, stopped), return_when=asyncio.FIRST_COMPLETED)
            if connection in done:
                connection.result()
        finally:
            self._onboarding_ws_connected = False
            # Stop receive, dispatch, heartbeat and cache tasks before closing
            # the socket so that a transport close cannot start a reconnect.
            pending = asyncio.all_tasks() - {asyncio.current_task()}
            for task in pending:
                task.cancel()
            await asyncio.sleep(0)
            # The SDK heartbeat awaits its interval in a finally block.
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await client._disconnect()

    def _mark_onboarding_connected(self) -> None:
        if self._onboarding_ws_ready is not None:
            self._onboarding_ws_ready()
            self._onboarding_ws_connected = True

    def _mark_ws_activity(self) -> None:
        """Record that the WS transport recently did something observable."""
        self._last_ws_activity_at = time.time()

    def _on_ws_reconnecting(self) -> None:
        """Called by lark-oapi when the socket drops and reconnect starts."""
        self._onboarding_ws_connected = False
        self._ws_reconnecting_since = time.time()
        self._mark_ws_activity()
        logger.warning("Feishu WebSocket reconnecting...")

    def _on_ws_reconnected(self) -> None:
        """Called by lark-oapi after a successful reconnect; refresh session id."""
        self._ws_reconnecting_since = None
        self._ws_session_id = str(uuid.uuid4())
        self._mark_ws_activity()
        self._mark_onboarding_connected()
        logger.info("Feishu WebSocket reconnected (session=%s)", self._ws_session_id)

    async def _cancel_watchdog(self) -> None:
        """Cancel the WS health watchdog task if it is running."""
        task = self._ws_watchdog_task
        self._ws_watchdog_task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def _prune_ws_orphans(self) -> None:
        """Drop references to orphaned WS threads that have finally exited."""
        if not self._ws_orphan_threads:
            return
        alive = [thread for thread in self._ws_orphan_threads if thread.is_alive()]
        exited = len(self._ws_orphan_threads) - len(alive)
        if exited:
            logger.info("Feishu WebSocket pruned %d exited orphan thread(s)", exited)
        self._ws_orphan_threads = alive

    async def _ws_watchdog_loop(self) -> None:
        """Restart the WS client when the daemon thread dies or reconnect stalls.

        Processing exceptions never reach here — they are handled in
        ``BaseChannel`` / workers. This only watches transport health so a
        silent SDK receive-loop death does not permanently mute the channel.
        """
        while self._running:
            await asyncio.sleep(_WS_WATCHDOG_INTERVAL)
            if not self._running:
                break
            self._prune_ws_orphans()
            if self._ws_orphan_threads:
                # Do not open another connection while an old one may still
                # hold a Feishu endpoint slot (EXCEED_CONN_LIMIT risk).
                logger.warning(
                    "Feishu WebSocket deferring health restart: %d orphan thread(s) still alive",
                    len(self._ws_orphan_threads),
                )
                continue
            if not self._ws_is_unhealthy():
                continue
            reason = self._ws_unhealthy_reason()
            logger.warning(
                "Feishu WebSocket unhealthy (%s); restarting",
                reason,
            )
            try:
                await self._restart_ws_client()
            except Exception:  # pylint: disable=broad-except
                # Keep the watchdog alive across arbitrary SDK restart failures.
                logger.exception("Feishu WebSocket restart failed")
            await asyncio.sleep(_WS_RESTART_BACKOFF_SECONDS)

    def _ws_unhealthy_reason(self) -> str:
        """Human-readable reason for the current unhealthy state."""
        thread = self._ws_thread
        if thread is None or not thread.is_alive():
            return "thread_dead"
        if self._ws_reconnecting_since is not None:
            age = time.time() - self._ws_reconnecting_since
            if age >= _WS_RECONNECT_STALE_SECONDS:
                return f"reconnect_stale={age:.0f}s"
        if self._last_ws_activity_at > 0:
            idle = time.time() - self._last_ws_activity_at
            if self._ws_reconnecting_since is None and idle >= _WS_ACTIVITY_STALE_SECONDS:
                return f"activity_stale={idle:.0f}s"
        return "unknown"

    def _ws_is_unhealthy(self) -> bool:
        """Return True when the WS transport needs a hard restart."""
        thread = self._ws_thread
        if thread is None or not thread.is_alive():
            return True
        if self._ws_reconnecting_since is not None:
            return (time.time() - self._ws_reconnecting_since) >= _WS_RECONNECT_STALE_SECONDS
        if self._last_ws_activity_at <= 0:
            return False
        return (time.time() - self._last_ws_activity_at) >= _WS_ACTIVITY_STALE_SECONDS

    async def _restart_ws_client(self) -> None:
        """Tear down and recreate the WS client while the channel stays running."""
        async with self._ws_restart_lock:
            if not self._running:
                return
            stopped = await self._stop_ws_client(force=False)
            if not stopped:
                logger.error(
                    "Skipping Feishu WS restart: previous thread still alive "
                    "(will retry after orphan exits or next watchdog tick)"
                )
                # Keep / set reconnecting marker so the next tick still sees unhealthy.
                if self._ws_reconnecting_since is None:
                    self._ws_reconnecting_since = time.time()
                return
            if self._running:
                await self._start_ws_client()

    def _request_ws_thread_shutdown(self) -> None:
        """Signal the owning loop, including when its thread has yet to start."""
        shutdown = self._ws_shutdown
        if shutdown is not None and not shutdown.done():
            shutdown.set_result(None)

    async def _stop_ws_client(self, *, force: bool = True) -> bool:
        """Stop the WebSocket client gracefully.

        Args:
            force: When True (channel ``stop``), clear references even if the
                thread is still alive and track it as an orphan. When False
                (watchdog restart), refuse to clear a live thread so we do not
                open a second Feishu connection.

        Returns:
            True if there is no live WS thread left owned by this channel.
        """
        self._request_ws_thread_shutdown()
        thread = self._ws_thread
        if thread is not None:
            await asyncio.to_thread(thread.join, _WS_THREAD_JOIN_TIMEOUT)
            if thread.is_alive():
                logger.warning(
                    "Feishu WebSocket thread did not exit within %.0fs (force=%s)",
                    _WS_THREAD_JOIN_TIMEOUT,
                    force,
                )
                if not force:
                    return False
                self._ws_orphan_threads.append(thread)
                logger.error(
                    "Feishu WebSocket thread orphaned; connection slot may remain until it exits"
                )

        self._ws_thread = None
        self._ws_shutdown = None
        self._ws_session_id = None
        if force:
            self._ws_reconnecting_since = None
        return True

    def _on_message_event(self, data: Any) -> None:
        """Handle incoming message event from lark-oapi dispatcher.

        This runs in the lark-oapi thread; enqueues via callback for async processing.
        Signature: (data: P2ImMessageReceiveV1) -> None
        """
        if not self._running:
            return

        try:
            event = data.event
            message = event.message
            sender = event.sender

            if not message or not sender:
                return

            # Skip bot messages
            sender_type = getattr(sender, "sender_type", "") or ""
            if sender_type == "bot":
                return
            if self._shared_meetings and (
                sender_type != "user"
                or message.chat_type != "p2p"
                or message.message_type != "text"
            ):
                return

            message_id = message.message_id
            if self._is_duplicate(message_id):
                logger.debug("Duplicate Feishu message ignored: %s", message_id)
                return

            sender_id_obj = getattr(sender, "sender_id", None)
            sender_id = ""
            if sender_id_obj and getattr(sender_id_obj, "open_id", None):
                sender_id = str(sender_id_obj.open_id).strip()

            if self._onboarding_dm_guard is not None and (
                sender_type != "user"
                or message.chat_type != "p2p"
                or getattr(data.header, "app_id", None) != self._config.app_id
                or not self._onboarding_dm_guard(
                    sender_id,
                    str(getattr(sender_id_obj, "union_id", "") or ""),
                    str(getattr(sender, "tenant_key", "") or ""),
                )
            ):
                return

            mentions = self._normalize_mentions(getattr(message, "mentions", None))

            # Build raw payload dict for parse_inbound
            raw_payload = {
                "message_id": message_id,
                "message_type": message.message_type,
                "content": message.content,
                "chat_id": message.chat_id,
                "chat_type": message.chat_type,
                "thread_id": getattr(message, "thread_id", "") or "",
                "mentions": mentions,
                "sender": {
                    "sender_id": sender_id,
                    "sender_type": sender_type,
                    "union_id": str(getattr(sender_id_obj, "union_id", "") or ""),
                    "tenant_key": str(getattr(sender, "tenant_key", "") or ""),
                },
                "create_time": data.header.create_time if data.header else "",
            }

            logger.info(
                "Feishu received message: id=%s type=%s sender=%s",
                message_id,
                message.message_type,
                sender_id[:10],
            )
            self._mark_ws_activity()

            # Add "Typing" reaction to acknowledge receipt (non-blocking)
            if self._shared_meetings is None and self._onboarding_dm_guard is None:
                self._add_reaction_async(message_id, "Typing")

            # Enqueue for processing
            if self._enqueue_callback:
                self._enqueue_callback(raw_payload)
                logger.info("Feishu message enqueued: %s", message_id)
            else:
                # Fallback: direct async handling (needs running loop)
                try:
                    loop = self._main_loop or asyncio.get_running_loop()
                    asyncio.run_coroutine_threadsafe(self.handle_inbound(raw_payload), loop)
                    logger.info("Feishu message dispatched (fallback): %s", message_id)
                except RuntimeError:
                    logger.error("Feishu: no running event loop, message DROPPED: %s", message_id)

        except Exception:  # pylint: disable=broad-except
            # SDK callbacks must not leak exceptions into the WebSocket dispatch thread.
            logger.exception("Error handling Feishu message event")

    def _on_meeting_invited_event(self, data: Any) -> None:
        """Move an explicit meeting invitation from the SDK thread onto our loop.

        A custom event handler works with both older and newer lark-oapi
        versions; its event is the same plain dictionary on both versions.
        """
        if not self._running or self._main_loop is None:
            return
        event = getattr(data, "event", None)
        if not isinstance(event, dict):
            logger.warning("Feishu meeting invitation ignored: missing event")
            return
        header = getattr(data, "header", None)
        event_id = str(getattr(header, "event_id", "") or "")
        tenant_key = str(getattr(header, "tenant_key", "") or "")
        try:
            if self._shared_meetings:
                self._main_loop.call_soon_threadsafe(
                    self._schedule_meeting_invitation, event, event_id, tenant_key
                )
            else:
                self._main_loop.call_soon_threadsafe(
                    self._schedule_meeting_invitation, event, event_id
                )
        except RuntimeError:
            logger.warning("Feishu meeting invitation ignored: channel loop is closed")

    def _on_meeting_ended_event(self, data: Any) -> None:
        event = getattr(data, "event", None)
        if self._running and self._main_loop and isinstance(event, dict):
            meeting = event.get("meeting") or {}
            meeting_id = str(meeting.get("id") or "")
            with contextlib.suppress(RuntimeError):
                self._main_loop.call_soon_threadsafe(
                    self._meetings.end_for_app, meeting_id, meeting.get("topic")
                )

    def _schedule_meeting_invitation(
        self, event: dict[str, Any], event_id: str, tenant_key: str = ""
    ) -> None:
        """Validate and deduplicate on the main loop, including SDK redeliveries."""
        if not self._running:
            return
        meeting = event.get("meeting")
        inviter = event.get("inviter")
        if not isinstance(meeting, dict) or not isinstance(inviter, dict):
            logger.warning("Feishu meeting invitation ignored: missing meeting or inviter")
            return
        meeting_no = str(meeting.get("meeting_no") or "").strip()
        inviter_id = meeting_open_id(inviter.get("id"))
        call_id = str(event.get("call_id") or "").strip()
        invitation_id = call_id or event_id
        if not re.fullmatch(r"[0-9]{9}", meeting_no) or not inviter_id or not invitation_id:
            logger.warning(
                "Feishu meeting invitation ignored: invalid meeting number, inviter or event ID"
            )
            return
        self._mark_ws_activity()
        if self._is_duplicate(f"meeting-invite:{invitation_id}"):
            return
        meeting_id = str(meeting.get("id") or "")
        options = {"meeting_id": meeting_id}
        if self._shared_meetings:
            options["tenant_key"] = tenant_key
        topic = meeting_topic(meeting.get("topic"))
        if topic:
            options["topic"] = topic
        accept = self._accept_meeting_invitation(meeting_no, call_id, inviter_id, **options)
        task = asyncio.create_task(
            accept,
            name=f"feishu-meeting-invite-{self.channel_id}",
        )
        self._meeting_invite_tasks.add(task)
        task.add_done_callback(self._meeting_invite_tasks.discard)

    async def _accept_meeting_invitation(
        self,
        meeting_no: str,
        call_id: str,
        inviter_id: str,
        *,
        meeting_id: str = "",
        tenant_key: str = "",
        topic: str = "",
    ) -> None:
        """Accept only explicit invitations using this channel's application token."""
        if self._shared_meetings and not await self._shared_meetings.member_allowed(
            inviter_id, tenant_key
        ):
            return
        payload: dict[str, Any] = {"join_type": 1, "join_identify": {"meeting_no": meeting_no}}
        if call_id:
            payload["call_id"] = call_id
        try:
            async with asyncio.timeout(30):
                http = await self._ensure_http()
                headers = await self._get_auth_headers()
                async with http.post(
                    f"{_API_BASE}/vc/v1/bots/join", headers=headers, json=payload
                ) as resp:
                    data = await resp.json()
                    code = data.get("code", -1)
                    if resp.status == 200 and code == 0:
                        meeting = (data.get("data") or {}).get("meeting") or {}
                        logger.info(
                            "Feishu meeting invitation accepted: meeting_id=%s",
                            meeting.get("id", ""),
                        )
                        session = self._meetings.open_session(
                            str(meeting.get("id") or ""), inviter_id
                        )
                        if session is not None:
                            session.set_topic(meeting_topic(meeting.get("topic")) or topic)
                        # The request can still be waiting for the host to admit us.
                        notice = "已接听你的会议邀请并提交入会请求。如有等候室，请主持人放行。"  # noqa: RUF001
                    elif await self._meetings.attach_if_present(meeting_id, inviter_id):
                        session = self._meetings.sessions.get(meeting_id)
                        if session is not None and not session.topic:
                            session.set_topic(topic)
                        notice = "机器人已在这场会议中。将继续接收会中提问。"
                    else:
                        logger.error(
                            "Feishu meeting join failed: status=%s code=%s log_id=%s",
                            resp.status,
                            code,
                            resp.headers.get("x-tt-logid", ""),
                        )
                        notice = (
                            f"会议入会失败 (错误码 {code}, HTTP {resp.status})。"
                            "请管理员确认应用已开通 vc:meeting.bot.join:write 权限和会议机器人能力，"  # noqa: RUF001
                            "并确认会议已允许智能体加入、主持人已放行。修正后可重新邀请。"
                        )
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError):
            logger.exception("Feishu meeting join request failed")
            notice = "会议入会请求失败，请检查网络和应用连接状态后重新邀请。"  # noqa: RUF001
        try:
            await self._send_message(
                receive_id=inviter_id,
                receive_id_type="open_id",
                msg_type="text",
                content=json.dumps({"text": notice}, ensure_ascii=False),
            )
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError):
            logger.exception("Failed to notify Feishu meeting inviter")

    @staticmethod
    def _normalize_mentions(raw_mentions: Any) -> list[dict[str, str]]:
        """Convert Feishu SDK mention objects into plain dicts for parse_inbound."""
        if not isinstance(raw_mentions, list | tuple) or not raw_mentions:
            return []
        mentions: list[dict[str, str]] = []
        for item in raw_mentions:
            if isinstance(item, dict):
                open_id = str(item.get("open_id") or "")
                id_obj = item.get("id")
                if not open_id and isinstance(id_obj, dict):
                    open_id = str(id_obj.get("open_id") or "")
                mentions.append(
                    {
                        "key": str(item.get("key") or ""),
                        "open_id": open_id,
                        "name": str(item.get("name") or ""),
                    }
                )
                continue
            id_obj = getattr(item, "id", None)
            open_id = ""
            if id_obj is not None and not isinstance(id_obj, dict):
                open_id = str(getattr(id_obj, "open_id", "") or "")
            elif isinstance(id_obj, dict):
                open_id = str(id_obj.get("open_id") or "")
            mentions.append(
                {
                    "key": str(getattr(item, "key", "") or ""),
                    "open_id": open_id,
                    "name": str(getattr(item, "name", "") or ""),
                }
            )
        return mentions

    # =========================================================================
    # Deduplication
    # =========================================================================

    def _is_duplicate(self, message_id: str) -> bool:
        """Check if a message_id has been seen recently.

        Uses an OrderedDict as a bounded LRU cache to track IDs.
        """
        if message_id in self._seen_message_ids:
            return True
        self._seen_message_ids[message_id] = time.time()
        # Evict oldest entries when exceeding max size
        while len(self._seen_message_ids) > _DEDUP_MAX_SIZE:
            self._seen_message_ids.popitem(last=False)
        return False

    # =========================================================================
    # Sending
    # =========================================================================

    def _enrich_push_metadata(
        self, subject: ChannelSubject, meta: dict[str, Any]
    ) -> dict[str, Any]:
        out = dict(meta)
        if subject.chat_type:
            out.setdefault("chat_type", subject.chat_type)
        # subject_id may be a thread_id (omt_…), which is not a send target;
        # prefer the chat/open id when backfilling the routing handle.
        alias_subject_fields(out, str(out.get("chat_id") or "") or subject.subject_id, "to_handle")
        return out

    async def _send_text(self, subject: ChannelSubject, text: str) -> None:
        """Send structured minutes as a native card; otherwise send a Markdown post.

        Uses msg_type="post" with tag="md" for markdown rendering.
        This allows code blocks, bold, links, etc. to display correctly in Feishu.

        Routing (thread reply vs. plain send) is resolved by :meth:`_deliver`.

        Args:
            subject: Target subject; metadata carries the routing handle.
            text: Message text (supports markdown).
        """
        if subject.metadata.get("meeting_id"):
            await self._meetings.send_text(subject, text)
            return
        from .feishu_minutes_card import build_meeting_minutes_card, resolve_minute_people

        card = build_meeting_minutes_card(text)
        minute_post = card is not None
        if card is not None:
            participants: list[dict[str, Any]] = []
            evidence = subject.metadata.get("feishu_meeting_evidence", [])
            selected = subject.metadata.get("meeting_card_id")
            for meeting in evidence if isinstance(evidence, list) else []:
                if not isinstance(meeting, dict) or (
                    selected and meeting.get("meeting_id") != selected
                ):
                    continue
                people = meeting.get("participants", [])
                if isinstance(people, list):
                    participants.extend(person for person in people if isinstance(person, dict))
            mentions = resolve_minute_people(
                participants, self._config.minutes_people, app_id=self._config.app_id
            )
            card = build_meeting_minutes_card(text, people=mentions)
            if card is not None:
                result = await self._deliver(
                    subject, msg_type="interactive", content=json.dumps(card, ensure_ascii=False)
                )
                if result.get("code") == 0:
                    return
                logger.warning("Feishu minutes card rejected; falling back to the original post")
        fallback = html.escape(text, quote=False) if minute_post else text
        content = json.dumps(self._build_post_content(fallback), ensure_ascii=False)
        await self._deliver(subject, msg_type="post", content=content)

    @staticmethod
    def _build_post_content(text: str) -> dict[str, Any]:
        """Build Feishu post content structure with markdown tag.

        Feishu 'post' message format uses nested content rows,
        each row containing elements with tags (md, img, etc.).
        """
        # Normalize: ensure newline before code fences for proper rendering
        normalized = re.sub(r"([^\n])(```)", r"\1\n\2", text) if text else ""

        content_rows: list[list[dict[str, Any]]] = []
        if normalized:
            content_rows.append([{"tag": "md", "text": normalized}])
        else:
            content_rows.append([{"tag": "md", "text": "[empty]"}])

        return {"zh_cn": {"content": content_rows}}

    async def _send_content(self, subject: ChannelSubject, parts: list[ContentPart]) -> None:
        """Send rich content parts (text, images, files) to Feishu.

        Text parts are concatenated into a single text message.
        Media parts are sent individually after uploading to Feishu.
        """
        text_segments: list[str] = []
        media_parts: list[ContentPart] = []

        for part in parts:
            if isinstance(part, TextContent):
                if part.text:
                    text_segments.append(part.text)
            else:
                media_parts.append(part)

        # Send combined text
        if text_segments:
            await self._send_text(subject, "\n".join(text_segments))

        # Send each media part
        for media in media_parts:
            await self._send_media(subject, media)

    async def _send_media(self, subject: ChannelSubject, media: ContentPart) -> None:
        """Upload and send a media file to Feishu.

        For images: reads bytes via MediaBackend, uploads to Feishu image API,
        sends image message with the resulting image_key.
        For files/audio: same flow with the file API.
        """
        if subject.metadata.get("meeting_id"):
            await self._send_text(
                subject, f"[附件：{self._get_media_label(media)}；请在小通会话中查看文件。]"
            )  # noqa: RUF001
            return
        try:
            if isinstance(media, ImageContent):
                image_key = await self._upload_image_to_feishu(media)
                content = json.dumps({"image_key": image_key})
                await self._deliver(subject, msg_type="image", content=content)
            elif isinstance(media, FileContent | AudioContent):
                file_key = await self._upload_file_to_feishu(media)
                filename = media.filename if isinstance(media, FileContent) else "audio"
                content = json.dumps({"file_key": file_key, "file_name": filename})
                await self._deliver(subject, msg_type="file", content=content)
            else:
                # Fallback: send URL as text
                url = self._get_media_url(media)
                if url:
                    label = self._get_media_label(media)
                    await self._send_text(subject, f"[{label}: {url}]")
        except Exception:  # pylint: disable=broad-except
            # MediaBackend and platform upload implementations may raise adapter-specific errors.
            logger.exception("Failed to send media to Feishu: %s", type(media).__name__)
            # Fallback: prefer URL link, otherwise mark as local-only attachment
            url = self._get_media_url(media)
            label = self._get_media_label(media)
            if url:
                await self._send_text(subject, f"[Attachment: {url}]")
            elif getattr(media, "local_path", None):
                await self._send_text(subject, f"[{label} (local upload failed)]")

    async def _deliver(
        self, subject: ChannelSubject, *, msg_type: str, content: str
    ) -> dict[str, Any]:
        """Route one outbound message, staying inside the originating thread.

        Messages that arrived in a Feishu thread are answered with the reply
        API so the response lands in that same topic; the plain send API would
        open a new topic instead. Falls back to a normal send when the source
        message can no longer be replied to.
        """
        meta = subject.metadata or {}
        thread_id = str(meta.get("thread_id") or "")
        reply_to = str(meta.get("message_id") or "")

        if thread_id and reply_to:
            data = await self._reply_message(reply_to, msg_type=msg_type, content=content)
            if data.get("code") == 0:
                return data
            logger.warning(
                "Feishu thread reply failed (code=%s), falling back to chat send: thread=%s",
                data.get("code"),
                thread_id[:16],
            )

        receive_id = str(meta.get("to_handle") or "") or subject.subject_id
        return await self._send_message(
            receive_id=receive_id,
            receive_id_type=self._resolve_receive_id_type(receive_id, meta),
            msg_type=msg_type,
            content=content,
        )

    async def _reply_message(
        self, message_id: str, *, msg_type: str, content: str
    ) -> dict[str, Any]:
        """Reply to a message inside its thread via the Feishu reply API."""
        http = await self._ensure_http()
        headers = await self._get_auth_headers()
        url = f"{_API_BASE}/im/v1/messages/{quote(message_id, safe='')}/reply"
        payload = {
            "msg_type": msg_type,
            "content": content,
            "reply_in_thread": True,
        }

        try:
            async with http.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                if data.get("code") == 0:
                    logger.info(
                        "Feishu thread reply sent: parent=%s msg_type=%s", message_id[:16], msg_type
                    )
                else:
                    logger.error(
                        "Feishu reply_message failed: code=%s msg=%s parent=%s",
                        data.get("code"),
                        data.get("msg", "unknown"),
                        message_id[:16],
                    )
                return data  # type: ignore[no-any-return]
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
            logger.exception("HTTP error replying to Feishu message %s", message_id[:16])
            return {"code": -1, "msg": "http_error"}

    async def finished_meeting_attendees(self, meeting_id: str) -> set[str] | None:
        """Read the confirmed Feishu user roster after the meeting ends."""
        if not meeting_id.isascii() or not meeting_id.isdigit():
            raise ValueError("Invalid Feishu meeting ID")
        http = await self._ensure_http()
        headers = await self._get_auth_headers()
        async with (
            asyncio.timeout(15),
            http.get(
                f"{_API_BASE}/vc/v1/meetings/{meeting_id}",
                params={"with_participants": "true", "user_id_type": "open_id"},
                headers=headers,
            ) as response,
        ):
            data = await response.json()
            if response.status != 200 or data.get("code") != 0:
                logger.warning("Feishu meeting roster unavailable: code=%s", data.get("code"))
                return None
        meeting = (data.get("data") or {}).get("meeting") or {}
        participants = meeting.get("participants")
        if str(meeting.get("id")) != meeting_id or str(meeting.get("status")) != "3":
            return None
        if not isinstance(participants, list):
            return None
        total = str(meeting.get("participant_count_accumulated") or "")
        if total.isdecimal() and int(total) > len(participants):
            return None
        return {
            open_id
            for person in participants
            if isinstance(person, dict)
            and str(person.get("user_type")) == "1"
            and str(person.get("first_join_time") or "").isascii()
            and str(person.get("first_join_time") or "").isdecimal()
            and int(person["first_join_time"]) > 0
            and re.fullmatch(r"ou_[a-f0-9]{32}", open_id := meeting_open_id(person.get("id")))
        }

    async def send_meeting_summary(
        self, recipient: str, card: dict[str, Any], *, delivery_key: str
    ) -> dict[str, Any]:
        return await self._send_message(
            recipient,
            "open_id",
            "interactive",
            json.dumps(card, ensure_ascii=False),
            delivery_key=delivery_key,
        )

    async def _send_message(
        self,
        receive_id: str,
        receive_id_type: str,
        msg_type: str,
        content: str,
        *,
        delivery_key: str = "",
    ) -> dict[str, Any]:
        """Send a message through the Feishu Messages API.

        Args:
            receive_id: Target identifier (open_id, chat_id, etc.).
            receive_id_type: One of 'open_id', 'chat_id', 'user_id', 'union_id'.
            msg_type: Message type (text, image, file, interactive, etc.).
            content: JSON-encoded message content.

        Returns:
            API response data dict.
        """
        http = await self._ensure_http()
        headers = await self._get_auth_headers()
        url = f"{_API_BASE}/im/v1/messages?receive_id_type={receive_id_type}"
        payload = {
            "receive_id": receive_id,
            "msg_type": msg_type,
            "content": content,
        }
        if delivery_key:
            payload["uuid"] = delivery_key

        try:
            async with http.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                code = data.get("code", -1)
                if code != 0:
                    logger.error(
                        "Feishu send_message failed: code=%s msg=%s receive_id=%s",
                        code,
                        data.get("msg", "unknown"),
                        receive_id[:16],
                    )
                else:
                    logger.info(
                        "Feishu message sent: receive_id=%s msg_type=%s", receive_id[:16], msg_type
                    )
                return data  # type: ignore[no-any-return]
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
            logger.exception("HTTP error sending Feishu message to %s", receive_id[:16])
            return {"code": -1, "msg": "http_error"}

    # =========================================================================
    # Media — fetch (with Bearer auth) + upload
    # =========================================================================

    async def fetch_remote_media(self, url: str) -> tuple[bytes, str]:
        """Download a URL, attaching tenant_access_token for Feishu API URLs."""
        http = await self._ensure_http()
        headers: dict[str, str] = {}
        if "open.feishu.cn" in url or "open-apis" in url:
            token = await self._refresh_token()
            headers["Authorization"] = f"Bearer {token}"
        async with http.get(url, headers=headers) as resp:
            resp.raise_for_status()
            content_type = resp.content_type or "application/octet-stream"
            return await resp.read(), content_type

    async def _upload_image_to_feishu(self, media: ImageContent) -> str:
        """Upload an image to Feishu and return the image_key.

        Reads bytes through :meth:`load_media_bytes` so the source can be a
        MediaBackend key or an external URL.
        """
        data, mime = await self.load_media_bytes(media)
        http = await self._ensure_http()
        token = await self._refresh_token()
        url = f"{_API_BASE}/im/v1/images"
        headers = {"Authorization": f"Bearer {token}"}

        form = _build_multipart_form(
            fields={"image_type": "message"},
            file_field="image",
            file_data=data,
            filename="image.png",
            content_type=mime or "image/png",
        )

        try:
            async with http.post(url, headers=headers, data=form) as resp:
                result = await resp.json()
                if result.get("code") != 0:
                    raise RuntimeError(f"Feishu image upload failed: {result.get('msg')}")
                return result["data"]["image_key"]  # type: ignore[no-any-return]
        except RuntimeError:
            raise
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as e:
            raise RuntimeError(f"Feishu image upload HTTP error: {e}") from e

    async def _upload_file_to_feishu(self, media: FileContent | AudioContent) -> str:
        """Upload a file (or audio) to Feishu and return the file_key.

        Reads bytes through :meth:`load_media_bytes` so the source can be a
        MediaBackend key or an external URL.
        """
        data, mime = await self.load_media_bytes(media)

        if isinstance(media, FileContent):
            filename = media.filename or "file"
            content_type = media.mime_type or mime or "application/octet-stream"
            file_type = self._guess_feishu_file_type(filename, content_type)
        else:
            filename = "audio.opus"
            file_type = "opus"
            content_type = media.mime_type or mime or "audio/ogg"

        http = await self._ensure_http()
        token = await self._refresh_token()
        api_url = f"{_API_BASE}/im/v1/files"
        headers = {"Authorization": f"Bearer {token}"}

        form = _build_multipart_form(
            fields={"file_type": file_type, "file_name": filename},
            file_field="file",
            file_data=data,
            filename=filename,
            content_type=content_type,
        )

        try:
            async with http.post(api_url, headers=headers, data=form) as resp:
                result = await resp.json()
                if result.get("code") != 0:
                    raise RuntimeError(f"Feishu file upload failed: {result.get('msg')}")
                return result["data"]["file_key"]  # type: ignore[no-any-return]
        except RuntimeError:
            raise
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as e:
            raise RuntimeError(f"Feishu file upload HTTP error: {e}") from e

    @staticmethod
    def _guess_feishu_file_type(filename: str, mime: str) -> str:
        """Map filename/mime to Feishu file_type enum value."""
        lower = filename.lower()
        if lower.endswith((".opus", ".ogg")):
            return "opus"
        if lower.endswith((".mp4", ".avi", ".mov", ".mkv")):
            return "mp4"
        if lower.endswith((".pdf",)):
            return "pdf"
        if lower.endswith((".doc", ".docx")):
            return "doc"
        if lower.endswith((".xls", ".xlsx")):
            return "xls"
        if lower.endswith((".ppt", ".pptx")):
            return "ppt"
        return "stream"

    # =========================================================================
    # Reactions (typing acknowledgement)
    # =========================================================================

    def _add_reaction_async(self, message_id: str, emoji_type: str = "Typing") -> None:
        """Add emoji reaction to a message (fire-and-forget from lark-oapi thread).

        Dispatches the async reaction call to the main event loop via
        run_coroutine_threadsafe, ensuring the shared aiohttp session and
        asyncio primitives are used in the correct loop context.
        """
        loop = self._main_loop
        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(self._add_reaction(message_id, emoji_type), loop)
        else:
            logger.debug("Feishu: main loop not available, skipping reaction")

    async def _add_reaction(self, message_id: str, emoji_type: str = "Typing") -> None:
        """Add an emoji reaction to a Feishu message via API.

        Runs in the main event loop (dispatched by _add_reaction_async).
        Uses a fresh aiohttp session for the actual POST to avoid holding
        the shared session during a fire-and-forget operation.

        Args:
            message_id: The message to react to.
            emoji_type: Feishu emoji type string (e.g. "Typing", "THUMBSUP", "OK").
        """
        try:
            token = await self._refresh_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            url = f"{_API_BASE}/im/v1/messages/{message_id}/reactions"
            payload = {"reaction_type": {"emoji_type": emoji_type}}

            async with (
                aiohttp.ClientSession() as session,
                session.post(url, headers=headers, json=payload) as resp,
            ):
                if resp.status == 200:
                    logger.debug("Feishu reaction added: %s on %s", emoji_type, message_id[:16])
                else:
                    body = await resp.text()
                    logger.debug("Feishu reaction failed: %d %s", resp.status, body[:100])
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
            logger.debug("Feishu _add_reaction error for %s", message_id[:16], exc_info=True)

    # =========================================================================
    # Inbound Parsing
    # =========================================================================

    def set_card_action_handler(self, handler: Any) -> None:
        """Register a host callback for non-meeting Feishu card buttons."""
        self._card_action_handler = handler

    def bind_proactive_card_handler(self, handler: Any) -> None:
        """Register a host callback for Phase 3 proactive advisor card buttons."""
        self._proactive_card_handler = handler

    def register_proactive_card_context(
        self,
        *,
        action_ids: Iterable[str] = (),
        finding_id: str = "",
        open_message_id: str,
        owner_ids: Iterable[str],
        channel_id: str | None = None,
    ) -> None:
        """Optionally cache sent card ownership/message context for instant guard checks."""
        clean_msg = str(open_message_id or "").strip()
        clean_owners = frozenset(str(o).strip() for o in owner_ids if str(o).strip())
        clean_channel = str(channel_id or self.channel_id or "").strip()
        if not clean_msg or not clean_owners:
            return
        ctx = {
            "open_message_id": clean_msg,
            "owner_ids": clean_owners,
            "channel_id": clean_channel,
        }
        keys = [str(aid).strip() for aid in action_ids if str(aid).strip()]
        clean_fid = str(finding_id or "").strip()
        if clean_fid:
            keys.append(f"finding:{clean_fid}")
        if not keys:
            return
        with self._proactive_card_lock:
            for key in keys:
                self._proactive_card_contexts[key] = ctx
                self._proactive_card_contexts.move_to_end(key)
            while len(self._proactive_card_contexts) > _DEDUP_MAX_SIZE:
                self._proactive_card_contexts.popitem(last=False)

    def _on_card_action_trigger(self, data: Any) -> Any:
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            P2CardActionTriggerResponse,
        )

        return P2CardActionTriggerResponse(self._card_action_response(data))

    def _card_action_response(self, data: Any) -> dict[str, Any]:
        event = getattr(data, "event", None)
        action = getattr(event, "action", None)
        value = getattr(action, "value", None)
        if isinstance(value, dict):
            action_name = value.get("action")
            if (
                value.get("kind") == PROACTIVE_CARD_ACTION_KIND
                or action_name in PROACTIVE_CARD_ACTIONS
            ):
                return self._proactive_card_action_response(data, value)
            if action_name in {"brief_sub_confirm", "brief_sub_dismiss"}:
                return self._brief_subscription_card_response(data, value)
        return self._shared_meeting_card_response(data)

    def _proactive_card_action_response(self, data: Any, value: dict[str, Any]) -> dict[str, Any]:
        handler = self._proactive_card_handler
        invalid = {"toast": {"type": "error", "content": "无法处理该操作，请稍后重试"}}
        if not callable(handler) or not self._running:
            return invalid
        header = getattr(data, "header", None)
        event_app = getattr(header, "app_id", "") or self._config.app_id
        if event_app != self._config.app_id:
            return invalid
        event = getattr(data, "event", None)
        action_obj = getattr(event, "action", None)
        action_tag = str(getattr(action_obj, "tag", "") or "").strip()
        if action_tag and action_tag != "button":
            return invalid
        kind = value.get("kind")
        action_name = value.get("action")
        raw_action_id = value.get("action_id")
        raw_finding_id = value.get("finding_id")
        raw_version = value.get("card_version", 1)
        if (
            kind != PROACTIVE_CARD_ACTION_KIND
            or not isinstance(action_name, str)
            or action_name not in PROACTIVE_CARD_ACTIONS
            or not isinstance(raw_action_id, str)
            or not isinstance(raw_finding_id, str)
            or isinstance(raw_version, bool)
            or not isinstance(raw_version, int)
            or raw_version < 1
        ):
            return invalid
        action_id = raw_action_id.strip()
        finding_id = raw_finding_id.strip()
        if not (1 <= len(action_id) <= 128) or not (1 <= len(finding_id) <= 128):
            return invalid

        operator = getattr(event, "operator", None)
        operator_union_id = str(getattr(operator, "union_id", "") or "").strip()
        operator_open_id = str(getattr(operator, "open_id", "") or "").strip()
        operator_tenant_key = str(getattr(operator, "tenant_key", "") or "").strip()
        operator_ids = {oid for oid in (operator_union_id, operator_open_id) if oid}
        open_message_id = self._card_open_message_id(data)
        channel_id = str(getattr(self, "channel_id", "") or "").strip()
        if not operator_ids or not open_message_id or not channel_id:
            return invalid
        claimed_channel = value.get("channel_id")
        if claimed_channel is not None and str(claimed_channel).strip() != channel_id:
            return {"toast": {"type": "error", "content": "操作与当前消息不匹配"}}

        event_id = str(getattr(header, "event_id", "") or "").strip()
        with self._proactive_card_lock:
            ctx = self._proactive_card_contexts.get(action_id) or (
                self._proactive_card_contexts.get(f"finding:{finding_id}")
            )
            if ctx is not None:
                if ctx["channel_id"] and ctx["channel_id"] != channel_id:
                    return {"toast": {"type": "error", "content": "操作与当前消息不匹配"}}
                if ctx["open_message_id"] and ctx["open_message_id"] != open_message_id:
                    return {"toast": {"type": "error", "content": "操作与当前消息不匹配"}}
                if ctx["owner_ids"] and not (ctx["owner_ids"] & operator_ids):
                    return {"toast": {"type": "error", "content": "只能由本人操作这张卡片"}}

        payload: dict[str, Any] = {
            "kind": PROACTIVE_CARD_ACTION_KIND,
            "action": action_name,
            "action_id": action_id,
            "finding_id": finding_id,
            "card_version": raw_version,
            "operator_union_id": operator_union_id,
            "operator_open_id": operator_open_id,
            "operator_tenant_key": operator_tenant_key,
            "open_message_id": open_message_id,
            "channel_id": channel_id,
            "event_id": event_id,
        }
        return self._run_proactive_card_handler(handler, payload, open_message_id, invalid)

    def _proactive_worker_loop(
        self, work_queue: queue.Queue[Any], stop_event: threading.Event
    ) -> None:
        while not stop_event.is_set():
            task = work_queue.get()
            if stop_event.is_set() or task is None:
                return
            try:
                task()
            except Exception:
                logger.exception("Feishu proactive card worker task failed")

    def _ensure_proactive_card_workers(self) -> None:
        with self._proactive_card_lock:
            if self._proactive_workers_stop.is_set():
                self._proactive_workers_stop = threading.Event()
            stop_event = self._proactive_workers_stop
            work_queue = self._proactive_card_queue
            alive = [t for t in self._proactive_card_workers if t.is_alive()]
            while len(alive) < _PROACTIVE_CARD_MAX_WORKERS:
                idx = len(alive) + 1
                worker = threading.Thread(
                    target=self._proactive_worker_loop,
                    args=(work_queue, stop_event),
                    name=f"feishu-proactive-card-{idx}",
                    daemon=True,
                )
                worker.start()
                alive.append(worker)
            self._proactive_card_workers = alive

    def _stop_proactive_card_workers(self) -> None:
        with self._proactive_card_lock:
            self._proactive_generation += 1
            stop_event = self._proactive_workers_stop
            stop_event.set()
            workers = self._proactive_card_workers
            self._proactive_card_workers = []
            work_queue = self._proactive_card_queue
            while True:
                try:
                    work_queue.get_nowait()
                except queue.Empty:
                    break
            for _ in range(len(workers)):
                with contextlib.suppress(queue.Full):
                    work_queue.put_nowait(None)
            self._proactive_pending_patches.clear()
            self._proactive_patching_msgs.clear()
            self._proactive_card_queue = queue.Queue(maxsize=_PROACTIVE_CARD_QUEUE_MAXSIZE)
            self._proactive_workers_stop = threading.Event()

    def _proactive_generation_active(
        self,
        generation: int | None,
        stop_event: threading.Event | None = None,
    ) -> bool:
        if not self._running:
            return False
        if stop_event is not None and stop_event.is_set():
            return False
        return generation is None or generation == self._proactive_generation

    def _apply_proactive_patch_result(
        self,
        *,
        open_message_id: str,
        action_name: str,
        seq: int,
        result: dict[str, Any],
        generation: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Atomically gate by server state/revision and enqueue/coalesce per message_id."""
        toast = result.get("toast")
        if isinstance(toast, dict) and toast.get("type") == "error":
            return
        if (
            result.get("rejected") is True
            or result.get("ok") is False
            or bool(result.get("repeated"))
            or result.get("stale") is True
            or result.get("noop") is True
            or result.get("unchanged") is True
            or result.get("should_patch") is False
            or result.get("apply_patch") is False
        ):
            return
        for key in ("state", "outcome", "status"):
            val = str(result.get(key) or "").strip().lower()
            if val in _PROACTIVE_SKIP_STATES:
                return

        card_wrap = result.get("card")
        card: dict[str, Any] | None = None
        if isinstance(card_wrap, dict):
            raw_data = card_wrap.get("data")
            if isinstance(raw_data, dict):
                card = raw_data
            elif "header" in card_wrap or "elements" in card_wrap:
                card = card_wrap
        if not isinstance(card, dict):
            return

        rev: int | None = None
        for key in ("revision", "card_revision", "state_version"):
            raw_rev = result.get(key)
            if isinstance(raw_rev, int) and not isinstance(raw_rev, bool):
                rev = raw_rev
                break
        status = str(result.get("status") or "").strip().lower()
        memory_action = action_name in ("proactive_memory_keep", "proactive_memory_disable")
        if memory_action and status not in ("applied", "memory_kept", "memory_disabled"):
            return
        is_terminal = (
            memory_action
            or (status in _PROACTIVE_TERMINAL_STATUSES)
            or (not status and action_name != "proactive_expand")
        )

        patch_card = dict(card)
        cfg = dict(patch_card.get("config") or {})
        cfg.setdefault("wide_screen_mode", True)
        cfg["update_multi"] = True
        cfg["enable_forward"] = False
        patch_card["config"] = cfg
        rank_key = (1, rev, seq) if rev is not None else (0, 0, seq)

        drain_owner: object | None = None
        with self._proactive_card_lock:
            if not self._proactive_generation_active(generation, stop_event):
                return
            state = self._proactive_msg_state.get(open_message_id)
            if state is None:
                state = {"next_seq": seq, "applied_seq": 0, "applied_rev": None, "terminal": False}
                self._proactive_msg_state[open_message_id] = state
            applied_rev = state["applied_rev"]
            applied_seq = int(state["applied_seq"])
            applied_terminal = bool(state["terminal"])
            if rev is not None:
                if applied_rev is not None and rev <= int(applied_rev):
                    return
                if applied_terminal and not is_terminal and applied_rev is None:
                    return
                state["applied_rev"] = rev
                state["applied_seq"] = max(applied_seq, seq)
            else:
                if applied_terminal and not is_terminal:
                    return
                if seq <= applied_seq:
                    return
                state["applied_seq"] = seq
            if is_terminal:
                state["terminal"] = True
            self._proactive_msg_state.move_to_end(open_message_id)

            existing = self._proactive_pending_patches.get(open_message_id)
            if existing is None or rank_key > existing[0]:
                self._proactive_pending_patches[open_message_id] = (rank_key, patch_card)
            if open_message_id not in self._proactive_patching_msgs:
                drain_owner = object()
                self._proactive_patching_msgs[open_message_id] = drain_owner

        if drain_owner is None:
            return
        try:
            while True:
                with self._proactive_card_lock:
                    if self._proactive_patching_msgs.get(open_message_id) is not drain_owner:
                        return
                    if not self._proactive_generation_active(generation, stop_event):
                        self._proactive_patching_msgs.pop(open_message_id, None)
                        return
                    queued = self._proactive_pending_patches.pop(open_message_id, None)
                    if queued is None:
                        self._proactive_patching_msgs.pop(open_message_id, None)
                        return
                    _, next_card = queued
                self._schedule_interactive_card_patch(
                    open_message_id, next_card, generation=generation
                )
        finally:
            with self._proactive_card_lock:
                if self._proactive_patching_msgs.get(open_message_id) is drain_owner:
                    self._proactive_patching_msgs.pop(open_message_id, None)

    def _run_proactive_card_handler(
        self,
        handler: Any,
        payload: dict[str, Any],
        open_message_id: str,
        invalid: dict[str, Any],
    ) -> dict[str, Any]:
        self._ensure_proactive_card_workers()
        action_name = str(payload.get("action") or "")
        event_id = str(payload.get("event_id") or "").strip()

        with self._proactive_card_lock:
            if event_id and event_id in self._seen_proactive_events:
                return {"toast": {"type": "info", "content": "该操作已处理"}}
            generation = self._proactive_generation
            stop_event = self._proactive_workers_stop
            state = self._proactive_msg_state.get(open_message_id)
            if state is None:
                state = {"next_seq": 0, "applied_seq": 0, "applied_rev": None, "terminal": False}
                self._proactive_msg_state[open_message_id] = state
                while len(self._proactive_msg_state) > _DEDUP_MAX_SIZE:
                    self._proactive_msg_state.popitem(last=False)
            else:
                self._proactive_msg_state.move_to_end(open_message_id)
            seq = int(state["next_seq"]) + 1

            def _execute() -> None:
                try:
                    result = handler(payload)
                    if inspect.isawaitable(result):

                        async def _await(awaitable: Any) -> Any:
                            return await awaitable

                        coro = _await(result)
                        loop = self._main_loop
                        if loop is not None and loop.is_running():
                            result = asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=15)
                        else:
                            result = asyncio.run(coro)
                except Exception:
                    logger.exception("Feishu proactive card action handler failed")
                    return
                if not isinstance(result, dict):
                    return
                self._apply_proactive_patch_result(
                    open_message_id=open_message_id,
                    action_name=action_name,
                    seq=seq,
                    result=result,
                    generation=generation,
                    stop_event=stop_event,
                )

            try:
                self._proactive_card_queue.put_nowait(_execute)
            except queue.Full:
                return {"toast": {"type": "info", "content": "当前操作较多，请稍后重试"}}
            state["next_seq"] = seq
            if event_id:
                self._seen_proactive_events[event_id] = time.time()
                while len(self._seen_proactive_events) > _DEDUP_MAX_SIZE:
                    self._seen_proactive_events.popitem(last=False)
        return {"toast": {"type": "info", "content": "处理中，请稍候…"}}

    def _brief_subscription_card_response(self, data: Any, value: dict[str, Any]) -> dict[str, Any]:
        handler = self._card_action_handler
        invalid = {"toast": {"type": "error", "content": "无法处理该操作，请稍后重试"}}
        if not callable(handler) or not self._running:
            return invalid
        event = getattr(data, "event", None)
        operator = getattr(event, "operator", None)
        header = getattr(data, "header", None)
        event_app = getattr(header, "app_id", "") or self._config.app_id
        if event_app != self._config.app_id:
            return invalid
        open_message_id = self._card_open_message_id(data)
        payload = {
            "action": str(value.get("action") or ""),
            "subscription_id": str(value.get("subscription_id") or ""),
            "user_id": value.get("user_id"),
            "agent_id": str(value.get("agent_id") or ""),
            "operator_union_id": str(getattr(operator, "union_id", "") or ""),
            "operator_open_id": str(getattr(operator, "open_id", "") or ""),
            "open_message_id": open_message_id,
        }
        return self._run_brief_card_handler(handler, payload, open_message_id, invalid)

    def _card_open_message_id(self, data: Any) -> str:
        event = getattr(data, "event", None)
        context = getattr(event, "context", None)
        for source in (context, event, data):
            if source is None:
                continue
            raw = (
                source.get("open_message_id")
                if isinstance(source, dict)
                else getattr(source, "open_message_id", None)
            )
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return ""

    def _run_brief_card_handler(
        self,
        handler: Any,
        payload: dict[str, Any],
        open_message_id: str,
        invalid: dict[str, Any],
    ) -> dict[str, Any]:
        box: dict[str, Any] = {}
        done = threading.Event()

        def _call() -> dict[str, Any]:
            try:
                result = handler(payload)
            except Exception:
                logger.exception("Feishu brief card action handler failed")
                return invalid
            return result if isinstance(result, dict) else invalid

        def _worker() -> None:
            try:
                box["result"] = _call()
            finally:
                done.set()

        threading.Thread(target=_worker, name="feishu-brief-card-action", daemon=True).start()
        processing = {"toast": {"type": "info", "content": "处理中，请稍候…"}}
        if not open_message_id and done.wait(_BRIEF_CARD_ACTION_FALLBACK_WAIT_SECONDS):
            result = box.get("result")
            return result if isinstance(result, dict) else invalid

        def _after_ack() -> None:
            done.wait()
            result = box.get("result")
            card_wrap = result.get("card") if isinstance(result, dict) else None
            card = card_wrap.get("data") if isinstance(card_wrap, dict) else None
            if open_message_id and isinstance(card, dict):
                self._schedule_interactive_card_patch(open_message_id, card)

        threading.Thread(target=_after_ack, name="feishu-brief-card-patch", daemon=True).start()
        return processing

    def _schedule_interactive_card_patch(
        self,
        message_id: str,
        card: dict[str, Any],
        generation: int | None = None,
    ) -> None:
        if not self._proactive_generation_active(generation):
            return
        loop = self._main_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._queue_async_card_patch, message_id, card, generation)
            return
        logger.debug("Feishu: main loop not available, skipping card patch")

    def _queue_async_card_patch(
        self,
        message_id: str,
        card: dict[str, Any],
        generation: int | None = None,
    ) -> None:
        if not self._proactive_generation_active(generation):
            return
        self._async_patch_pending[message_id] = (card, generation)
        task = self._async_patch_tasks.get(message_id)
        if task is None or task.done():
            self._async_patch_tasks[message_id] = asyncio.create_task(
                self._drain_async_card_patches(message_id),
                name=f"feishu-card-patch-{message_id[:16]}",
            )

    async def _drain_async_card_patches(self, message_id: str) -> None:
        try:
            while True:
                queued = self._async_patch_pending.pop(message_id, None)
                if queued is None:
                    return
                next_card, generation = queued
                if not self._proactive_generation_active(generation):
                    continue
                await self._patch_interactive_card(message_id, next_card, generation=generation)
        finally:
            if self._async_patch_tasks.get(message_id) is asyncio.current_task():
                self._async_patch_tasks.pop(message_id, None)
            if message_id in self._async_patch_pending:
                pending_card, pending_generation = self._async_patch_pending.pop(message_id)
                self._queue_async_card_patch(message_id, pending_card, pending_generation)

    async def _patch_interactive_card(
        self,
        message_id: str,
        card: dict[str, Any],
        generation: int | None = None,
    ) -> None:
        """Update an existing interactive card after a delayed brief-button action."""
        if not self._proactive_generation_active(generation):
            return
        try:
            token = await self._refresh_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            url = f"{_API_BASE}/im/v1/messages/{quote(message_id, safe='')}"
            payload = {"content": json.dumps(card, ensure_ascii=False)}
            http = await self._ensure_http()
            if not self._proactive_generation_active(generation):
                return
            async with http.patch(url, headers=headers, json=payload) as resp:
                data = await resp.json()
            if data.get("code") != 0:
                logger.warning(
                    "Feishu card patch failed: code=%s msg=%s message_id=%s",
                    data.get("code"),
                    data.get("msg", "unknown"),
                    message_id[:16],
                )
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
            logger.debug("Feishu card patch error for %s", message_id[:16], exc_info=True)

    def _on_shared_meeting_card_action(self, data: Any) -> Any:
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            P2CardActionTriggerResponse,
        )

        return P2CardActionTriggerResponse(self._shared_meeting_card_response(data))

    def _shared_meeting_card_response(self, data: Any) -> dict[str, Any]:
        shared = self._shared_meetings
        loop = self._main_loop
        if not shared or self._config.shared_list_buttons is not True:
            return {}
        invalid = {
            "toast": {"type": "error", "content": shared.options.message("card_action_invalid")}
        }
        event = getattr(data, "event", None)
        action = getattr(event, "action", None)
        value = getattr(action, "value", None)
        operator = getattr(event, "operator", None)
        sender = getattr(operator, "open_id", "")
        tenant = getattr(operator, "tenant_key", "")
        header = getattr(data, "header", None)
        event_id = getattr(header, "event_id", "")
        event_app = getattr(header, "app_id", "") or self._config.app_id
        meeting_id = value.get("meeting_id") if isinstance(value, dict) else None
        if (
            not self._running
            or loop is None
            or event_app != self._config.app_id
            or not isinstance(value, dict)
            or value.get("action") != MEETING_MINUTES_ACTION
            or getattr(action, "tag", "") != "button"
            or not isinstance(meeting_id, str)
            or not re.fullmatch(r"[0-9]{1,40}", meeting_id)
            or not isinstance(sender, str)
            or not re.fullmatch(r"ou_[0-9a-f]{32}", sender)
            or not tenant
            or tenant != shared.options.tenant_key
            or not isinstance(event_id, str)
            or not 1 <= len(event_id) <= 128
        ):
            return invalid
        try:
            loop.call_soon_threadsafe(
                self._enqueue_shared_meeting_card, event_id, sender, tenant, meeting_id
            )
        except RuntimeError:
            return invalid
        return {"toast": {"type": "info", "content": shared.options.message("card_action_queued")}}

    def _enqueue_shared_meeting_card(
        self, event_id: str, sender: str, tenant: str, meeting_id: str
    ) -> None:
        if not self._running or self._is_duplicate(f"shared-meeting-card:{event_id}"):
            return
        # Clicks and typed commands use the same membership and archive checks.
        self.enqueue(
            {
                "message_id": f"card:{event_id}",
                "message_type": "text",
                "chat_type": "p2p",
                "content": json.dumps({"text": f"/minutes {meeting_id}"}),
                "sender": {"sender_id": sender, "sender_type": "user", "tenant_key": tenant},
            }
        )

    async def _preprocess_inbound(self, message: InboundMessage) -> None:
        if self._shared_meetings:
            return
        await super()._preprocess_inbound(message)
        await self._meetings.attach_evidence(message)

    async def _process_inbound(self, message: InboundMessage, subject: ChannelSubject) -> bool:
        if self._shared_meetings:
            if message.metadata.get("chat_type") != "p2p" or message.metadata.get("meeting_id"):
                return False
            return await self._shared_meetings.handle(
                str(message.metadata.get("sender_id") or ""),
                str(message.metadata.get("sender_tenant_key") or ""),
                message.text,
            )
        if message.metadata.get("meeting_id"):
            return await self._meetings.process(message, subject)
        return await super()._process_inbound(message, subject)

    def parse_inbound(self, raw_payload: Any) -> InboundMessage:
        """Parse a Feishu native message payload into InboundMessage.

        Expected payload structure (from _on_message_event):
            {
                "message_id": str,
                "message_type": str,  # "text", "image", "file", "sticker", etc.
                "content": str,       # JSON-encoded content
                "chat_id": str,
                "chat_type": str,     # "p2p" or "group"
                "mentions": [{"key", "open_id", "name"}, ...],
                "sender": {"sender_id": str, "sender_type": str},
                "create_time": str,   # milliseconds timestamp
            }
        """
        if isinstance(raw_payload, InboundMessage):
            return raw_payload

        if not isinstance(raw_payload, dict):
            raise ValueError(f"FeishuChannel.parse_inbound expects dict, got {type(raw_payload)}")

        sender_id = raw_payload.get("sender", {}).get("sender_id", "unknown")
        chat_id = raw_payload.get("chat_id", "")
        chat_type = raw_payload.get("chat_type", "p2p")
        thread_id = str(raw_payload.get("thread_id", "") or "")
        message_type = raw_payload.get("message_type", "text")
        raw_content = raw_payload.get("content", "{}")
        create_time = raw_payload.get("create_time", "")
        mentions = raw_payload.get("mentions") or []
        if not isinstance(mentions, list):
            mentions = []

        # Parse session key: DM vs group
        session_id = self._ws_session_id or "feishu-unconnected"

        # Parse timestamp
        timestamp = time.time()
        if create_time:
            with contextlib.suppress(ValueError, TypeError):
                timestamp = int(create_time) / 1000.0

        # Parse content JSON
        try:
            content_data = json.loads(raw_content) if isinstance(raw_content, str) else raw_content
        except (json.JSONDecodeError, TypeError):
            content_data = {}

        # Feishu message resources can only be downloaded with the message ID
        # that the resource key belongs to.
        message_id = str(raw_payload.get("message_id", ""))
        parts = self._parse_content_parts(message_type, content_data, message_id=message_id)

        # Strip @bot placeholders from text so the agent sees clean content.
        if mentions:
            parts = self._strip_bot_mentions_from_parts(parts, mentions)

        # Build metadata for reply routing
        to_handle = chat_id if chat_type == "group" else sender_id
        # A Feishu thread is its own conversation: keying the subject by
        # thread_id gives one agent session per topic instead of one per chat.
        subject_id = thread_id or to_handle
        # Subject chat_type uses the shared gateway vocabulary ("direct"/"group")
        # while metadata keeps the Feishu-native value for send routing.
        subject_chat_type = "group" if chat_type == "group" else "direct"
        bot_mentioned = self._is_bot_mentioned(chat_type, mentions)
        metadata: dict[str, Any] = {
            "message_id": message_id,
            "chat_id": chat_id,
            "chat_type": chat_type,
            "to_handle": to_handle,
            "sender_id": sender_id,
            "sender_union_id": str(raw_payload.get("sender", {}).get("union_id") or ""),
            "sender_tenant_key": str(raw_payload.get("sender", {}).get("tenant_key") or ""),
            "bot_mentioned": bot_mentioned,
            "mentions": mentions,
        }
        if thread_id:
            metadata["thread_id"] = thread_id

        return InboundMessage(
            channel_id=self.channel_id,
            channel_type=self.channel_type,
            tenant_id=self._tenant_id,
            channel_subject=ChannelSubject(
                subject_id=subject_id,
                chat_type=subject_chat_type,
                metadata=metadata,
            ),
            channel_session_id=session_id,
            content=parts,
            metadata=metadata,
            timestamp=timestamp,
        )

    def _is_bot_mentioned(self, chat_type: str, mentions: list[Any]) -> bool:
        """Return whether this message @mentions the bot (group activation hint).

        DMs always count as addressed to the bot. Group activation for
        ``group_context`` relies on ``metadata.bot_mentioned``.
        """
        if chat_type != "group":
            return True
        if not mentions:
            return False
        bot_id = self._bot_open_id
        if not bot_id:
            # Identity unknown: any structured mention may be the bot. Prefer
            # activating over silently dropping @bot turns when group_context
            # is enabled.
            return True
        for mention in mentions:
            if not isinstance(mention, dict):
                continue
            if str(mention.get("open_id") or "") == bot_id:
                return True
        return False

    def _strip_bot_mentions_from_parts(
        self,
        parts: list[ContentPart],
        mentions: list[Any],
    ) -> list[ContentPart]:
        """Remove Feishu ``@_user_N`` placeholders that refer to this bot.

        Preserves intentional newlines; only tidies spaces left by the removed
        mention tokens.
        """
        bot_keys = self._bot_mention_keys(mentions)
        if not bot_keys:
            return parts
        updated: list[ContentPart] = []
        for part in parts:
            if isinstance(part, TextContent) and part.text:
                text = part.text
                for key in bot_keys:
                    text = text.replace(key, "")
                # Collapse runs of spaces/tabs created by the removal, keep \\n.
                text = re.sub(r"[^\S\n]{2,}", " ", text)
                text = re.sub(r"[^\S\n]+\n", "\n", text)
                text = re.sub(r"\n[^\S\n]+", "\n", text)
                text = text.strip(" \t")
                updated.append(TextContent(text=text) if text != part.text else part)
            else:
                updated.append(part)
        return updated

    def _bot_mention_keys(self, mentions: list[Any]) -> list[str]:
        """Return mention placeholder keys that refer to this bot."""
        bot_id = self._bot_open_id
        if not bot_id:
            return []
        keys: list[str] = []
        for mention in mentions:
            if not isinstance(mention, dict):
                continue
            if str(mention.get("open_id") or "") != bot_id:
                continue
            key = str(mention.get("key") or "").strip()
            if key:
                keys.append(key)
        return keys

    def _parse_content_parts(
        self,
        message_type: str,
        content_data: dict[str, Any],
        *,
        message_id: str,
    ) -> list[ContentPart]:
        """Convert Feishu message content into a list of ContentPart objects."""
        parts: list[ContentPart] = []

        if message_type == "text":
            text = content_data.get("text", "")
            if text:
                parts.append(TextContent(text=text))

        elif message_type == "image":
            image_key = content_data.get("image_key", "")
            if image_key and message_id:
                download_url = self._build_resource_url(
                    message_id, image_key, resource_type="image"
                )
                parts.append(ImageContent(url=download_url, alt_text=image_key))

        elif message_type == "file":
            file_key = content_data.get("file_key", "")
            filename = content_data.get("file_name", "")
            if file_key and message_id:
                download_url = self._build_resource_url(message_id, file_key, resource_type="file")
                parts.append(FileContent(url=download_url, filename=filename))

        elif message_type == "audio":
            file_key = content_data.get("file_key", "")
            if file_key and message_id:
                download_url = self._build_resource_url(message_id, file_key, resource_type="file")
                parts.append(AudioContent(url=download_url))

        elif message_type == "sticker":
            # Feishu does not allow downloading sticker bytes via the resource
            # API. Keep a visible marker (and the file_key) so the turn is not
            # silently empty after the Typing reaction.
            file_key = str(content_data.get("file_key", "") or "")
            label = f"[Sticker: {file_key}]" if file_key else "[Sticker]"
            parts.append(TextContent(text=label))

        elif message_type == "post":
            # Rich text post — extract text, emotions, and embedded images.
            text, media_parts = self._extract_post_parts(content_data, message_id=message_id)
            if text:
                parts.append(TextContent(text=text))
            parts.extend(media_parts)

        elif message_type == "interactive":
            # Card message — extract text representation
            text = content_data.get("text", "") or "[Interactive Card]"
            parts.append(TextContent(text=text))

        else:
            # Unknown type — store raw as text
            logger.debug("Unknown Feishu message_type: %s", message_type)
            parts.append(TextContent(text=f"[Unsupported message type: {message_type}]"))

        # Ensure we always have at least one content part
        if not parts:
            parts.append(TextContent(text=""))

        return parts

    @staticmethod
    def _build_resource_url(message_id: str, resource_key: str, *, resource_type: str) -> str:
        """Build the authenticated download URL for a resource in a message."""
        encoded_message_id = quote(message_id, safe="")
        encoded_resource_key = quote(resource_key, safe="")
        return f"{_API_BASE}/im/v1/messages/{encoded_message_id}/resources/{encoded_resource_key}?type={resource_type}"

    @staticmethod
    def _extract_post_parts(
        content_data: dict[str, Any],
        *,
        message_id: str,
    ) -> tuple[str, list[ContentPart]]:
        """Extract text and media from a Feishu post (rich text) message.

        Post content structure: ``{"title": str, "content": [[{tag, ...}]]}``.
        Text-like tags become plain text; ``img`` becomes :class:`ImageContent`
        (downloadable); ``emotion`` becomes a textual emoji marker.
        """
        lines: list[str] = []
        media: list[ContentPart] = []
        title = content_data.get("title", "")
        if title:
            lines.append(str(title))

        # Some Feishu post payloads nest under a language key (zh_cn / en_us).
        paragraphs = content_data.get("content", [])
        if not paragraphs:
            for value in content_data.values():
                if isinstance(value, dict) and isinstance(value.get("content"), list):
                    paragraphs = value["content"]
                    if not title and value.get("title"):
                        lines.append(str(value["title"]))
                    break

        for paragraph in paragraphs:
            if not isinstance(paragraph, list):
                continue
            line_parts: list[str] = []
            for element in paragraph:
                if not isinstance(element, dict):
                    continue
                tag = element.get("tag", "")
                if tag in {"text", "md"}:
                    line_parts.append(str(element.get("text", "") or ""))
                elif tag == "a":
                    href = element.get("href", "")
                    text = element.get("text", href)
                    line_parts.append(f"{text}({href})" if href else str(text))
                elif tag == "at":
                    line_parts.append(f"@{element.get('user_name', element.get('user_id', ''))}")
                elif tag == "emotion":
                    emoji = element.get("emoji_type") or element.get("emoji") or "emoji"
                    line_parts.append(f"[{emoji}]")
                elif tag == "img":
                    image_key = str(element.get("image_key", "") or "")
                    if image_key and message_id:
                        download_url = FeishuChannel._build_resource_url(
                            message_id, image_key, resource_type="image"
                        )
                        media.append(ImageContent(url=download_url, alt_text=image_key))
                    elif image_key:
                        line_parts.append(f"[Image: {image_key}]")
                elif tag == "media":
                    file_key = str(element.get("file_key", "") or "")
                    if file_key and message_id:
                        download_url = FeishuChannel._build_resource_url(
                            message_id, file_key, resource_type="file"
                        )
                        media.append(
                            FileContent(
                                url=download_url, filename=str(element.get("file_name") or "")
                            )
                        )
                    elif file_key:
                        line_parts.append(f"[File: {file_key}]")
                elif tag == "code_block":
                    language = element.get("language", "")
                    code = element.get("text", "") or ""
                    fence = f"```{language}\n{code}\n```" if language else f"```\n{code}\n```"
                    line_parts.append(fence)
            if line_parts:
                lines.append("".join(line_parts))

        return "\n".join(lines), media

    @staticmethod
    def _extract_post_text(content_data: dict[str, Any]) -> str:
        """Extract plain text from a Feishu post (rich text) message.

        Kept for backwards compatibility with callers/tests that only need text.
        """
        text, _media = FeishuChannel._extract_post_parts(content_data, message_id="")
        return text

    # =========================================================================
    # Helpers
    # =========================================================================

    @staticmethod
    def _resolve_receive_id_type(to_handle: str, meta: dict[str, Any]) -> str:
        """Determine the receive_id_type based on target handle and metadata.

        Returns 'chat_id' for group chats, 'open_id' for DMs.
        """
        chat_type = meta.get("chat_type", "")
        if chat_type == "group":
            return "chat_id"
        # Heuristic: Feishu chat_ids start with "oc_", open_ids start with "ou_"
        if to_handle.startswith("oc_"):
            return "chat_id"
        return "open_id"


# =============================================================================
# Module-level helpers
# =============================================================================


def _build_multipart_form(
    fields: dict[str, str],
    file_field: str,
    file_data: bytes,
    filename: str,
    content_type: str,
) -> Any:
    """Build an aiohttp FormData for multipart/form-data upload."""
    form = aiohttp.FormData()
    for key, value in fields.items():
        form.add_field(key, value)
    form.add_field(
        file_field,
        file_data,
        filename=filename,
        content_type=content_type,
    )
    return form
