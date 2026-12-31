"""Contracts owned by the polling and delivery use cases."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from ..models import ResetEvent

type Clock = Callable[[], float]
type Stream = Literal["forecast", "confirmed"]
type Snapshots = dict[str | None, list[ResetEvent]]


class FetchFailed(Exception):
    def __init__(self, reason: str, *, retry_after: float | None = None):
        super().__init__(reason)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Source:
    name: str
    fetch: Callable[[], Snapshots]


class PollStore(Protocol):
    def provider_ready(self, provider: str, now: float) -> bool: ...
    def cool_provider(self, provider: str, until: float) -> None: ...
    def latest_confirmed_at(self) -> datetime | None: ...
    def record_snapshots(self, snapshots: Snapshots, webhook_ids: list[str], now: float) -> int: ...


@dataclass(frozen=True)
class MessageRef:
    message_id: str
    channel_id: str
    guild_id: str | None = None


@dataclass(frozen=True)
class PendingDelivery:
    id: int
    webhook_id: str
    event: ResetEvent
    detected_at: str
    attempts: int
    due_at: float
    message: MessageRef | None = None
    previous: ResetEvent | None = None
    reminder: bool = False

    @property
    def window_changed(self) -> bool:
        return (
            self.previous is not None
            and self.previous.forecast_window != self.event.forecast_window
        )

    @property
    def action(self) -> str:
        if self.reminder and self.message:
            return "reminder" if self.message.guild_id else "resolve_link"
        return "edit" if self.message else "post"


class DeliveryQueue(Protocol):
    def advance(self, delivery: PendingDelivery, result: "SendResult", cooldown: float) -> None: ...
    def heads(self, webhook_ids: list[str]) -> list[PendingDelivery]: ...
    def pending_count(self, webhook_ids: list[str]) -> int: ...
    def delivered(self, delivery_id: int, webhook_id: str, cooldown_until: float = 0) -> None: ...
    def failed(
        self, delivery_id: int, webhook_id: str, reason: str, retry_at: float | None
    ) -> None: ...


@dataclass(frozen=True)
class SendResult:
    """A successful send may still impose a cooldown on the next delivery."""

    error: str | None = None
    retryable: bool = False
    delay: float = 0
    message: MessageRef | None = None
    missing: bool = False


type Sender = Callable[[PendingDelivery], SendResult]
