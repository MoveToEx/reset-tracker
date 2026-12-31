"""Bind HTTP providers and configured webhooks to the application ports."""

import logging

import httpx

from .application.ports import (
    Clock,
    FetchFailed,
    PendingDelivery,
    SendResult,
    Snapshots,
    Source,
    Stream,
)
from .diagnostics import log_exception, remember_webhook
from .discord import forecast_request, forecast_result
from .http import retry_delay
from .providers import Provider, ProviderError
from .templates import RenderError, WebhookConfig, render_request


def bind_source(
    provider: Provider, stream: Stream, client: httpx.Client, clock: Clock
) -> Source | None:
    if stream == "confirmed":
        fetch = getattr(provider, "fetch_confirmations", None)
        if fetch is None:
            return None
        namespaces = getattr(provider, "confirmation_namespaces", ("confirmed",))
    else:
        fetch = provider.fetch
        namespaces = getattr(provider, "cache_namespaces", None)

    def collect() -> Snapshots:
        try:
            events = fetch(client)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            delay = retry_delay(exc.response, clock())
            if status == 429 and delay is None:
                delay = 0
            log_exception(
                logging.WARNING,
                "provider=%s stream=%s outcome=http_error status=%s",
                provider.name,
                stream,
                status,
            )
            raise FetchFailed(f"http_{status}", retry_after=delay) from exc
        except (httpx.HTTPError, ProviderError) as exc:
            log_exception(
                logging.WARNING,
                "provider=%s stream=%s outcome=failed error=%s",
                provider.name,
                stream,
                type(exc).__name__,
            )
            raise FetchFailed(type(exc).__name__) from exc

        if namespaces is None:
            return {getattr(provider, "cache_namespace", None): events}
        return {
            namespace: [event for event in events if event.kind == namespace]
            for namespace in namespaces
        }

    return Source(provider.name, collect)


class WebhookSender:
    def __init__(self, webhooks: tuple[WebhookConfig, ...], client: httpx.Client, clock: Clock):
        self.webhooks = {webhook.id: webhook for webhook in webhooks}
        self.client = client
        self.clock = clock
        for webhook in webhooks:
            remember_webhook(webhook.url, webhook.headers)

    def __call__(self, delivery: PendingDelivery) -> SendResult:
        webhook = self.webhooks[delivery.webhook_id]
        forecast = webhook.preset == "discord" and delivery.event.kind == "forecast"
        if delivery.message and not forecast:
            return SendResult(error="discord_preset_required")
        try:
            request = (
                forecast_request(webhook, delivery)
                if forecast
                else render_request(webhook, delivery.event, delivery.detected_at)
            )
            response = self.client.request(
                request.method, request.url, headers=request.headers, content=request.body
            )
        except (RenderError, httpx.HTTPError, httpx.InvalidURL) as exc:
            reason = "render_error" if isinstance(exc, RenderError) else type(exc).__name__
            log_exception(
                logging.WARNING,
                "endpoint=%s delivery=%s exception=%s",
                webhook.id,
                delivery.id,
                reason,
            )
            permanent = isinstance(exc, (RenderError, httpx.InvalidURL, httpx.UnsupportedProtocol))
            return SendResult(error=reason, retryable=not permanent)

        delay = retry_delay(response, self.clock()) or 0
        if forecast:
            result = forecast_result(delivery, response, delay)
            if result is not None:
                return result
        if response.is_success:
            return SendResult(delay=delay)
        status = response.status_code
        return SendResult(
            error=f"http_{status}", retryable=status in (408, 429) or status >= 500, delay=delay
        )
