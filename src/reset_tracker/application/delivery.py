import logging
from dataclasses import dataclass

from .ports import Clock, DeliveryQueue, Sender

logger = logging.getLogger("reset_tracker")


def retry_delay(attempts: int, server_delay: float) -> float:
    backoff = min(3600, 30 * 2 ** min(attempts, 7))
    return max(backoff, server_delay)


@dataclass
class Dispatcher:
    queue: DeliveryQueue
    webhook_ids: list[str]
    send: Sender
    clock: Clock

    def dispatch_due(self) -> tuple[int, int]:
        """Attempt one due event per endpoint so polling cannot be starved by a backlog."""
        attempted = failed = 0
        for delivery in self.queue.heads(self.webhook_ids):
            if delivery.due_at > self.clock():
                continue
            attempted += 1
            endpoint = delivery.webhook_id
            result = self.send(delivery)
            if result.error is None:
                cooldown = self.clock() + result.delay if result.delay else 0
                if result.message or result.missing:
                    self.queue.advance(delivery, result, cooldown)
                else:
                    self.queue.delivered(delivery.id, endpoint, cooldown)
                logger.info(
                    "endpoint=%s delivery=%s outcome=%s action=%s",
                    endpoint,
                    delivery.id,
                    "schedule_replacement" if result.missing else "delivered",
                    delivery.action,
                )
                continue

            failed += 1
            retry_at = None
            if result.retryable:
                retry_at = self.clock() + retry_delay(delivery.attempts, result.delay)
            self.queue.failed(delivery.id, endpoint, result.error, retry_at)
            logger.warning(
                "endpoint=%s delivery=%s outcome=%s reason=%s action=%s",
                endpoint,
                delivery.id,
                "retry" if result.retryable else "paused",
                result.error,
                delivery.action,
            )
        return attempted, failed

    def drain(self) -> bool:
        while self.dispatch_due()[0]:
            pass
        return self.queue.pending_count(self.webhook_ids) == 0

    def next_delay(self) -> float | None:
        heads = self.queue.heads(self.webhook_ids)
        return min(head.due_at for head in heads) - self.clock() if heads else None
