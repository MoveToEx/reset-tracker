"""Exercise the core workflows with no HTTP client, templates or database."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

from conftest import Clock

from reset_tracker.application.delivery import Dispatcher
from reset_tracker.application.polling import Poller
from reset_tracker.application.ports import (
    DeliveryQueue,
    FetchFailed,
    PendingDelivery,
    PollStore,
    SendResult,
    Source,
)
from reset_tracker.discovery import Occurrence, match_occurrence


def test_later_id_match_wins_over_an_exact_effect_match(make_event):
    event = make_event(kind="confirmed", reset_id="reset-42")
    event = replace(event, effective_at=event.announced_at, effective_at_source="effective_at")
    by_time = Occurrence(
        "a", event.announced_at, "global", "post-a", None, None, event.effective_at
    )
    by_id = Occurrence(
        "b",
        event.announced_at + timedelta(days=1),
        "global",
        "post-b",
        event.reset_id,
        event.source_url,
        None,
    )
    assert match_occurrence(event, [by_time, by_id], window_seconds=0) == by_id


def test_closest_anchor_wins_and_ties_favor_earlier_anchor(make_event):
    event = make_event(kind="confirmed")
    earlier = Occurrence(
        "a", event.announced_at - timedelta(minutes=5), "global", "a", None, None, None
    )
    later = replace(earlier, id="b", anchor_at=event.announced_at + timedelta(minutes=5))
    assert match_occurrence(event, [later, earlier], window_seconds=300) == earlier
    moved = replace(event, announced_at=event.announced_at + timedelta(seconds=1))
    assert match_occurrence(moved, [earlier, later], window_seconds=600) == later


def test_stale_forecast_after_fallback_still_initializes_its_snapshot(make_event):
    event = make_event()
    clock = Clock()
    store = Mock(spec=PollStore)
    store.provider_ready.return_value = True
    store.latest_confirmed_at.return_value = event.announced_at
    store.record_snapshots.return_value = 0
    sources = [
        Source("limited", Mock(side_effect=FetchFailed("limited", retry_after=5))),
        Source("stale", lambda: {"forecast": [event]}),
        Source("unused", Mock(side_effect=AssertionError("already fetched a valid snapshot"))),
    ]
    assert Poller(store, ["first"], clock, sources, []).poll("forecast")
    store.cool_provider.assert_called_once_with("limited:forecast", clock() + 60)
    store.record_snapshots.assert_called_once_with({"forecast": []}, ["first"], clock())


def test_backoff_starts_after_sending_and_keeps_longer_server_delay(make_event):
    clock = Clock()
    queue = Mock(spec=DeliveryQueue)
    queue.heads.return_value = [
        PendingDelivery(1, "first", make_event(), "now", 100, clock()),
        PendingDelivery(2, "second", make_event(), "now", 1, clock()),
    ]

    def send(delivery):
        clock.advance(10)
        if delivery.webhook_id == "first":
            return SendResult(error="limited", retryable=True, delay=7200)
        return SendResult(delay=12)

    dispatcher = Dispatcher(queue, ["first", "second"], send, clock)
    assert dispatcher.dispatch_due() == (2, 1)
    queue.failed.assert_called_once_with(1, "first", "limited", 8210)
    queue.delivered.assert_called_once_with(2, "second", 1032)
