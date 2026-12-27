"""Acknowledged Feishu card delivery through the existing channel adapter."""

from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from octop_gateway.channels.feishu import FeishuChannel
    from octop_gateway.manager import ChannelManager

    from octop.infra.db.repos.sessions import SessionRow

logger = logging.getLogger(__name__)


class FeishuCardRejected(RuntimeError):
    """Feishu confirmed it did not deliver the interactive card."""


@dataclass(frozen=True)
class FeishuCardPush:
    receive_id: str
    card: dict[str, Any]
    fallback_text: str | None
    allow_text_fallback: bool = True
    delivery_key: str = ""


def _delivery_key_kwargs(adapter: Any, delivery_key: str) -> dict[str, str]:
    """Pass Feishu uuid only when the adapter accepts ``delivery_key``."""
    if not delivery_key:
        return {}
    send = getattr(adapter, "_send_message", None)
    if send is None:
        return {}
    try:
        params = inspect.signature(send).parameters
    except (TypeError, ValueError):
        return {}
    if "delivery_key" in params or any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in params.values()
    ):
        return {"delivery_key": delivery_key}
    return {}


def interactive_card_accepted(result: dict[str, Any] | None) -> bool:
    """True only when Feishu acknowledged an interactive card delivery."""
    if not isinstance(result, dict) or result.get("code") != 0:
        return False
    data = result.get("data")
    msg_type = ""
    if isinstance(data, dict):
        msg_type = str(data.get("msg_type") or "")
    if not msg_type:
        msg_type = str(result.get("msg_type") or "")
    return msg_type == "interactive"


def is_feishu_personal_dm(session: SessionRow) -> bool:
    """Strict gate ensuring a Feishu session is a personal DM, never a group/thread chat.

    Note: in Feishu, both p2p DMs and group chats carry ``chat_id="oc_..."``.
    Group chats are blocked via ``chat_type``/``channel_chat_type``/``meta["chat_type"]``
    and by rejecting group recipient handles (``channel_subject_id`` / ``to_handle``).
    """
    if session.channel_type != "feishu" or not session.channel_id:
        return False
    if session.chat_type != "dm":
        return False
    if (session.channel_chat_type or "").lower() in {"group", "topic_group"}:
        return False
    meta = session.channel_metadata or {}
    if str(meta.get("chat_type") or "").lower() in {"group", "topic_group"}:
        return False
    for handle in (
        session.channel_subject_id,
        meta.get("to_handle"),
    ):
        text = str(handle or "").strip()
        if text.startswith(("oc_", "omt_")):
            return False
    return True


async def send_feishu_card(
    manager: ChannelManager | None,
    channel_id: str,
    push: FeishuCardPush,
    *,
    pre_send_check: Callable[[], bool] | None = None,
    send_started: list[bool] | None = None,
) -> dict[str, Any]:
    channel = manager.get_channel(channel_id) if manager is not None else None
    if channel is None or channel.channel_type != "feishu":
        raise RuntimeError(f"feishu channel {channel_id!r} not available on this node")
    if not push.receive_id.startswith(("ou_", "on_")):
        raise ValueError("Feishu card delivery requires a personal recipient")
    adapter = cast("FeishuChannel", channel)
    recipient_type = "union_id" if push.receive_id.startswith("on_") else "open_id"
    send_kwargs = _delivery_key_kwargs(adapter, push.delivery_key)

    try:
        await adapter._acquire_rate_slot()
    except Exception as exc:
        raise RuntimeError("feishu card send aborted before request") from exc
    if manager is not None and manager.get_channel(channel_id) is not channel:
        raise RuntimeError(f"feishu channel {channel_id!r} lease lost")
    if pre_send_check is not None and not pre_send_check():
        raise RuntimeError(f"feishu channel {channel_id!r} lease lost")
    if send_started is not None:
        send_started[0] = True
    result = await adapter._send_message(
        receive_id=push.receive_id,
        receive_id_type=recipient_type,
        msg_type="interactive",
        content=json.dumps(push.card, ensure_ascii=False),
        **send_kwargs,
    )
    code = result.get("code") if isinstance(result, dict) else None
    if type(code) is int and code == 0:
        return result
    # An uncertain transport failure can occur after a message was accepted.
    # Only retry in another format on an explicit OpenAPI rejection.
    if type(code) is not int or (code == -1 and result.get("msg") == "http_error"):
        raise RuntimeError(f"feishu card delivery unconfirmed (code={code!r})")

    if not push.allow_text_fallback or push.fallback_text is None:
        raise FeishuCardRejected(f"feishu card rejected (code={code})")

    if manager is not None and manager.get_channel(channel_id) is not channel:
        raise RuntimeError(f"feishu channel {channel_id!r} lease lost")
    if pre_send_check is not None and not pre_send_check():
        raise RuntimeError(f"feishu channel {channel_id!r} lease lost")
    logger.warning("Feishu card rejected (code=%s); sending plain text", code)
    result = await adapter._send_message(
        receive_id=push.receive_id,
        receive_id_type=recipient_type,
        msg_type="text",
        content=json.dumps({"text": push.fallback_text}, ensure_ascii=False),
        **send_kwargs,
    )
    code = result.get("code") if isinstance(result, dict) else None
    if type(code) is not int or code != 0:
        raise RuntimeError("feishu plain-text fallback rejected")
    return result
