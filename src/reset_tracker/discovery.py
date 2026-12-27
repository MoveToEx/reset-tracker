"""Reset matching and notification decisions, independent of persistence."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Self

from .models import BANKED_STATES, ResetEvent


@dataclass(frozen=True)
class Occurrence:
    id: str
    anchor_at: datetime
    scope: str
    representative_identity: str
    reset_id: str | None
    reset_source: str | None
    effective_at: datetime | None

    @classmethod
    def start(cls, occurrence_id: str, identity: str, event: ResetEvent) -> Self:
        return cls(
            id=occurrence_id,
            anchor_at=event.recorded_at,
            scope=event.scope,
            representative_identity=identity,
            reset_id=event.reset_id,
            reset_source=event.source_url if event.reset_id else None,
            effective_at=event.explicit_effect,
        )

    def with_evidence(self, event: ResetEvent) -> Self:
        """Fill gaps without rewriting the first post, anchor, or existing evidence."""
        if self.reset_id is None and event.reset_id is not None:
            return replace(
                self,
                reset_id=event.reset_id,
                reset_source=event.source_url,
                effective_at=self.effective_at or event.explicit_effect,
            )
        if self.effective_at is None and event.explicit_effect is not None:
            return replace(self, effective_at=event.explicit_effect)
        return self


def match_occurrence(
    event: ResetEvent, candidates: Iterable[Occurrence], window_seconds: int
) -> Occurrence | None:
    """Prefer a tracker ID, then an explicit effect time, then the nearest fixed anchor."""
    exact = event.explicit_effect
    effect_match = None
    best = None
    best_key = None
    for candidate in candidates:
        if candidate.scope != event.scope:
            continue
        if event.reset_id is not None and candidate.reset_source == event.source_url:
            if candidate.reset_id == event.reset_id:
                return candidate
            if candidate.reset_id is not None:
                continue
        if exact is not None and candidate.effective_at is not None:
            if candidate.effective_at != exact:
                continue
            # Candidates are ordered by anchor and ID. Keep looking for a stronger ID.
            if effect_match is None:
                effect_match = candidate
            continue
        distance = abs((event.recorded_at - candidate.anchor_at).total_seconds())
        if not window_seconds or distance > window_seconds:
            continue
        key = (distance, candidate.anchor_at, candidate.id)
        if best_key is None or key < best_key:
            best, best_key = candidate, key
    return effect_match or best


def ordered_events(events: Iterable[ResetEvent]) -> list[ResetEvent]:
    """Use the newest version of each post. Process earlier anchors first."""
    unique: dict[str, ResetEvent] = {}
    for event in events:
        previous = unique.get(event.identity)
        if previous is None or event.recorded_at >= previous.recorded_at:
            unique[event.identity] = event
    return sorted(unique.values(), key=lambda event: (event.recorded_at, event.identity))


@dataclass(frozen=True)
class Discovery:
    identity: str
    timestamp: datetime
    created: bool
    occurrence_id: str | None = None
    progressed: bool = False

    @classmethod
    def post(cls, event: ResetEvent, inserted: bool, previous_state: str | None) -> Self:
        if previous_state is None:
            return cls(event.identity, event.recorded_at, inserted)
        # A banked grant can advance long after newer grants have been seen.
        advanced = event.banked_rank > BANKED_STATES.index(previous_state)
        return cls(event.identity, event.recorded_at, inserted and advanced, progressed=advanced)


def select_notifications(
    discoveries: Iterable[Discovery], *, initialized: bool, watermark: datetime | None
) -> tuple[list[Discovery], datetime | None]:
    """Select one alert per occurrence and compute the next watermark."""
    unique: dict[str, Discovery] = {}
    for item in discoveries:
        key = item.occurrence_id or item.identity
        if item.created or key not in unique:
            unique[key] = item
    ordered = sorted(unique.values(), key=lambda item: (item.timestamp, item.identity))
    if not ordered:
        return [], watermark
    latest = ordered[-1].timestamp
    eligible = ordered if initialized else ordered[-1:]
    alerts = [
        item
        for item in eligible
        if item.created
        and (not initialized or item.progressed or watermark is None or item.timestamp >= watermark)
    ]
    return alerts, max(latest, watermark) if watermark is not None else latest
