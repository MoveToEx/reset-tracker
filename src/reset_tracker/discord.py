"""Discord forecast message edits and linked change notices."""

import json
import re
from dataclasses import replace
from datetime import datetime

import httpx

from .application.ports import MessageRef, PendingDelivery, SendResult
from .templates import RenderedRequest, WebhookConfig, _limit, render_request


def _time(value: datetime | None) -> str:
    return f"<t:{int(value.timestamp())}:f>" if value else "Unspecified"


def _label(value: str | None) -> str:
    return _limit(" ".join(value.split()), 300) if value else "Unspecified"


def _notice(delivery: PendingDelivery, message: MessageRef) -> bytes:
    old, new = delivery.previous, delivery.event
    assert old is not None
    lines = ["📝 **Reset forecast updated**"]
    if old.expected_at != new.expected_at:
        lines.append(f"Expected by ~~{_time(old.expected_at)}~~ → **{_time(new.expected_at)}**")
    if old.window_label != new.window_label:
        lines.append(f"Window ~~{_label(old.window_label)}~~ → **{_label(new.window_label)}**")
    link = (
        f"https://discord.com/channels/{message.guild_id}/{message.channel_id}/{message.message_id}"
    )
    lines.append(f"[View updated forecast](<{link}>)")
    return json.dumps({"content": "\n".join(lines), "allowed_mentions": {"parse": []}}).encode()


def forecast_request(webhook: WebhookConfig, delivery: PendingDelivery) -> RenderedRequest:
    message = delivery.message
    if delivery.reminder and message:
        headers = httpx.Headers(webhook.headers or {})
        url = httpx.URL(webhook.url)
        if delivery.action == "resolve_link":
            # Discord's REST message object need not include the guild ID.
            return RenderedRequest("GET", str(url.copy_with(query=None)), dict(headers), b"")
        headers["Content-Type"] = "application/json"
        return RenderedRequest(
            "POST",
            str(url.copy_set_param("wait", "true")),
            dict(headers),
            _notice(delivery, message),
        )

    request = render_request(webhook, delivery.event, delivery.detected_at)
    if not message:
        return request
    url = httpx.URL(request.url).copy_remove_param("wait")
    path = url.path.rstrip("/") + "/messages/" + message.message_id
    return replace(request, method="PATCH", url=str(url.copy_with(path=path)))


def _snowflake(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) else None


def forecast_result(
    delivery: PendingDelivery, response: httpx.Response, delay: float
) -> SendResult | None:
    try:
        data = response.json() if response.content else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    message = delivery.message
    if not response.is_success:
        if (
            response.status_code == 404
            and message
            and not delivery.reminder
            and data.get("code") == 10008
        ):
            return SendResult(missing=True, delay=delay)
        return None
    guild = _snowflake(data.get("guild_id"))
    if delivery.reminder:
        assert message
        if delivery.action == "reminder":
            return SendResult(delay=delay)
        if not guild:
            return SendResult(error="missing_discord_guild")
        return SendResult(message=replace(message, guild_id=guild), delay=delay)
    if message:
        return SendResult(message=replace(message, guild_id=guild or message.guild_id), delay=delay)
    mid, channel = _snowflake(data.get("id")), _snowflake(data.get("channel_id"))
    if mid and channel:
        return SendResult(message=MessageRef(mid, channel, guild), delay=delay)
    # An accepted POST must not be retried just because a proxy omitted the receipt.
    return SendResult(delay=delay)
