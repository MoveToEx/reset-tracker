"""Composition root for the service. Resource lifetimes belong to the caller."""

import time

import httpx

from .application.delivery import Dispatcher
from .application.polling import Poller
from .application.ports import Clock, Source, Stream
from .application.runner import Runner
from .config import Settings
from .gateways import WebhookSender, bind_source
from .providers import PROVIDERS, Provider
from .storage import Store


class Tracker(Runner):
    def __init__(
        self,
        settings: Settings,
        store: Store,
        client: httpx.Client,
        *,
        providers: list[Provider] | None = None,
        clock: Clock = time.time,
    ):
        if providers is None:
            providers = [PROVIDERS[name]() for name in settings.providers]

        def sources(stream: Stream) -> list[Source]:
            return [
                source
                for provider in providers
                if (source := bind_source(provider, stream, client, clock)) is not None
            ]

        send = WebhookSender(settings.webhooks, client, clock)
        store.editable_webhooks = {w.id for w in settings.webhooks if w.preset == "discord"}
        webhook_ids = list(send.webhooks)
        super().__init__(
            poller=Poller(store, webhook_ids, clock, sources("forecast"), sources("confirmed")),
            dispatcher=Dispatcher(store, webhook_ids, send, clock),
            forecast_interval=settings.interval_seconds,
            confirmation_interval=settings.confirmation_interval_seconds,
        )

    def poll(self) -> bool:
        return self.poller.poll("forecast")

    def poll_confirmations(self) -> bool:
        return self.poller.poll("confirmed")

    def dispatch_due(self) -> tuple[int, int]:
        return self.dispatcher.dispatch_due()
