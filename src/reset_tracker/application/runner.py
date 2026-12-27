import math
import threading
import time
from dataclasses import dataclass

from .delivery import Dispatcher
from .polling import Poller
from .ports import Clock, Stream


@dataclass
class Runner:
    poller: Poller
    dispatcher: Dispatcher
    forecast_interval: int
    confirmation_interval: int

    def once(self) -> bool:
        confirmed = self.poller.poll("confirmed")
        fetched = self.poller.poll("forecast")
        drained = self.dispatcher.drain()
        return confirmed and fetched and drained

    def run(self, stop: threading.Event, *, monotonic: Clock = time.monotonic) -> None:
        # Confirmations run first on coincident ticks to suppress fulfilled forecasts.
        intervals: dict[Stream, int] = {}
        if self.poller.confirmations:
            intervals["confirmed"] = self.confirmation_interval
        intervals["forecast"] = self.forecast_interval
        started_at = monotonic()
        next_polls = dict.fromkeys(intervals, started_at)
        while not stop.is_set():
            for stream, deadline in next_polls.items():
                if stop.is_set():
                    return
                if monotonic() >= deadline:
                    self.poller.poll(stream)
                    interval = intervals[stream]
                    # Advance from the original deadline, skipping missed ticks.
                    ticks = math.floor((monotonic() - deadline) / interval) + 1
                    next_polls[stream] = deadline + ticks * interval
            if stop.is_set():
                return
            self.dispatcher.dispatch_due()
            delivery_delay = self.dispatcher.next_delay()
            wait = min(next_polls.values()) - monotonic()
            if delivery_delay is not None:
                wait = min(wait, delivery_delay)
            stop.wait(max(0, min(60, wait)))
