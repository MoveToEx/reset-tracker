import logging
from dataclasses import dataclass

from .ports import Clock, FetchFailed, PollStore, Source, Stream

logger = logging.getLogger("reset_tracker")


@dataclass
class Poller:
    store: PollStore
    webhook_ids: list[str]
    clock: Clock
    forecasts: list[Source]
    confirmations: list[Source]

    def poll(self, stream: Stream) -> bool:
        sources = self.confirmations if stream == "confirmed" else self.forecasts
        if stream == "confirmed" and not sources:
            return True
        for source in sources:
            state_id = f"{source.name}:{stream}"
            # A legacy cooldown applies to both streams until it expires.
            now = self.clock()
            if not all(self.store.provider_ready(key, now) for key in (source.name, state_id)):
                logger.info("provider=%s stream=%s outcome=cooldown", source.name, stream)
                continue
            try:
                snapshots = source.fetch()
            except FetchFailed as exc:
                if exc.retry_after is not None:
                    self.store.cool_provider(state_id, self.clock() + max(60, exc.retry_after))
                continue

            if stream == "forecast":
                latest = self.store.latest_confirmed_at()
                if latest is not None:
                    snapshots = {
                        namespace: [
                            event
                            for event in events
                            if event.kind != "forecast" or event.announced_at > latest
                        ]
                        for namespace, events in snapshots.items()
                    }

            # A valid empty snapshot initializes its namespace and ends fallback.
            queued = self.store.record_snapshots(snapshots, self.webhook_ids, self.clock())
            logger.info(
                "provider=%s stream=%s outcome=success resets=%s queued=%s",
                source.name,
                stream,
                sum(map(len, snapshots.values())),
                queued,
            )
            return True
        logger.warning("poll stream=%s outcome=all_providers_unavailable", stream)
        return False
