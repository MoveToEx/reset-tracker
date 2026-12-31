from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from uuid import uuid4

from .application.ports import MessageRef, PendingDelivery, SendResult, Snapshots
from .discovery import Discovery, Occurrence, match_occurrence, ordered_events, select_notifications
from .models import ResetEvent, parse_timestamp, timestamp_text
from .schema import initialize


def _occurrence(row: sqlite3.Row) -> Occurrence:
    return Occurrence(
        id=row["id"],
        anchor_at=parse_timestamp(row["anchor_at"]),
        scope=row["scope"],
        representative_identity=row["representative_identity"],
        reset_id=row["reset_id"],
        reset_source=row["reset_source"],
        effective_at=parse_timestamp(row["effective_at"]) if row["effective_at"] else None,
    )


class Store:
    def __init__(self, path: Path, *, confirmation_dedup_window_seconds: int = 1800):
        self.confirmation_dedup_window_seconds = confirmation_dedup_window_seconds
        self.editable_webhooks: set[str] = set()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path), timeout=5)
        self.connection.row_factory = sqlite3.Row
        try:
            initialize(self.connection, self._associate_confirmation)
        except BaseException:
            self.connection.close()
            raise

    def __enter__(self) -> Store:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def _associate_confirmation(self, identity: str, event: ResetEvent) -> Discovery:
        row = self.connection.execute(
            "SELECT o.* FROM reset_occurrences o JOIN reset_sources s ON o.id = s.occurrence_id "
            "WHERE s.event_identity IN (?, ?) LIMIT 1",
            (event.identity, event.identity.removeprefix("confirmed:")),
        ).fetchone()
        if row is not None:
            occurrence = _occurrence(row)
        else:
            rows = self.connection.execute(
                "SELECT * FROM reset_occurrences WHERE scope = ? ORDER BY anchor_at, id",
                (event.scope,),
            )
            occurrence = match_occurrence(
                event, map(_occurrence, rows), self.confirmation_dedup_window_seconds
            )
        if occurrence is None:
            saved = Occurrence.start("reset-" + uuid4().hex, identity, event)
        else:
            saved = occurrence.with_evidence(event)
        if saved != occurrence:
            self._save_occurrence(saved)
        self.connection.execute(
            "INSERT OR IGNORE INTO reset_sources(event_identity, occurrence_id) VALUES (?, ?)",
            (identity, saved.id),
        )
        return Discovery(
            saved.representative_identity, saved.anchor_at, occurrence is None, saved.id
        )

    def _save_occurrence(self, occurrence: Occurrence) -> None:
        self.connection.execute(
            "INSERT INTO reset_occurrences"
            "(id, anchor_at, scope, representative_identity, reset_id, reset_source, effective_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
            "reset_id = excluded.reset_id, reset_source = excluded.reset_source, "
            "effective_at = excluded.effective_at",
            (
                occurrence.id,
                timestamp_text(occurrence.anchor_at),
                occurrence.scope,
                occurrence.representative_identity,
                occurrence.reset_id,
                occurrence.reset_source,
                timestamp_text(occurrence.effective_at) if occurrence.effective_at else None,
            ),
        )

    def _metadata(self, key: str) -> str | None:
        row = self.connection.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_metadata(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO metadata(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def record_snapshot(
        self,
        events: list[ResetEvent],
        webhook_ids: list[str],
        now: float,
        *,
        cache_namespace: str | None = None,
    ) -> int:
        return self.record_snapshots({cache_namespace: events}, webhook_ids, now)

    def record_snapshots(
        self,
        snapshots: Snapshots,
        webhook_ids: list[str],
        now: float,
    ) -> int:
        """Commit all streams and their deliveries together, with separate watermarks."""
        with self.connection:
            return sum(
                self._record_snapshot(events, webhook_ids, now, namespace)
                for namespace, events in snapshots.items()
            )

    def _record_snapshot(
        self,
        events: list[ResetEvent],
        webhook_ids: list[str],
        now: float,
        cache_namespace: str | None,
    ) -> int:
        prefix = f"{cache_namespace}:" if cache_namespace else ""
        watermark = self._metadata(prefix + "watermark")
        previous = parse_timestamp(watermark) if watermark else None
        ordered = ordered_events(events)
        discoveries = [self._save_event(event) for event in ordered]
        alerts, latest = select_notifications(
            discoveries,
            initialized=self._metadata(prefix + "initialized") == "1",
            watermark=previous,
        )
        detected_at = timestamp_text(datetime.fromtimestamp(now, UTC))
        queued = 0
        for event in ordered:
            if event.kind == "forecast" and (previous is None or event.recorded_at >= previous):
                for endpoint in self.editable_webhooks.intersection(webhook_ids):
                    queued += self._revise_forecast(event, endpoint, now)
        for alert in alerts:
            for webhook_id in webhook_ids:
                queued += self.connection.execute(
                    "INSERT OR IGNORE INTO deliveries"
                    "(event_identity, webhook_id, detected_at, next_attempt_at, occurrence_id) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (alert.identity, webhook_id, detected_at, now, alert.occurrence_id),
                ).rowcount
        if latest is not None and latest != previous:
            self._set_metadata(prefix + "watermark", timestamp_text(latest))
        self._set_metadata(prefix + "initialized", "1")
        return queued

    def _revise_forecast(self, event: ResetEvent, endpoint: str, now: float) -> int:
        row = self.connection.execute(
            "SELECT d.id,d.status,e.payload,m.desired,m.message_id FROM deliveries d "
            "JOIN events e ON e.identity=d.event_identity "
            "LEFT JOIN forecast_messages m ON m.delivery_id=d.id "
            "WHERE d.event_identity=? AND d.webhook_id=?",
            (event.identity, endpoint),
        ).fetchone()
        if not row:
            return 0
        last = ResetEvent.from_dict(json.loads(row["desired"] or row["payload"]))
        if not last.forecast_changed(event):
            return 0
        # Older installations have no Discord ID. Only replace on a window correction.
        if row["status"] == "delivered" and not row["message_id"]:
            if last.forecast_window == event.forecast_window:
                return 0
        self.connection.execute(
            "INSERT INTO forecast_messages(delivery_id,desired) VALUES (?,?) "
            "ON CONFLICT(delivery_id) DO UPDATE SET desired=excluded.desired",
            (row["id"], json.dumps(event.to_dict())),
        )
        # Coalesce revisions without disturbing a retry or an outstanding reminder.
        return self.connection.execute(
            "UPDATE deliveries SET status='pending',attempts=0,next_attempt_at=? "
            "WHERE id=? AND status='delivered'",
            (now, row["id"]),
        ).rowcount

    def _save_event(self, event: ResetEvent) -> Discovery:
        identity = event.identity
        previous_state = None
        if event.kind == "banked":
            previous_state = self._banked_state(event)
        elif event.kind == "confirmed":
            # Preserve original timeline alerts without mistaking commitments for confirmations.
            legacy_id = identity.removeprefix("confirmed:")
            legacy = self.connection.execute(
                "SELECT payload FROM events WHERE identity = ?", (legacy_id,)
            ).fetchone()
            if legacy and json.loads(legacy["payload"]).get("kind", "confirmed") == "confirmed":
                identity = legacy_id

        # The historical column name holds the ordering timestamp. The payload keeps both dates.
        inserted = self.connection.execute(
            "INSERT OR IGNORE INTO events(identity, announced_at, payload) VALUES (?, ?, ?)",
            (
                identity,
                timestamp_text(event.recorded_at),
                json.dumps(event.to_dict(), ensure_ascii=False),
            ),
        ).rowcount
        if event.kind == "confirmed":
            return self._associate_confirmation(identity, event)
        return Discovery.post(event, bool(inserted), previous_state)

    def _banked_state(self, event: ResetEvent) -> str | None:
        identities = event.banked_identities
        placeholders = ", ".join("?" for _ in identities)
        rows = self.connection.execute(
            f"SELECT identity FROM events WHERE identity IN ({placeholders})",
            tuple(identities.values()),
        )
        seen = {row["identity"] for row in rows}
        return next((state for state in reversed(identities) if identities[state] in seen), None)

    def provider_ready(self, provider: str, now: float) -> bool:
        row = self.connection.execute(
            "SELECT cooldown_until FROM provider_state WHERE provider = ?", (provider,)
        ).fetchone()
        return row is None or row["cooldown_until"] <= now

    def latest_confirmed_at(self) -> datetime | None:
        row = self.connection.execute("SELECT MAX(anchor_at) FROM reset_occurrences").fetchone()
        return parse_timestamp(row[0]) if row[0] is not None else None

    def cool_provider(self, provider: str, until: float) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT INTO provider_state(provider, cooldown_until) VALUES (?, ?) "
                "ON CONFLICT(provider) DO UPDATE SET "
                "cooldown_until = MAX(provider_state.cooldown_until, excluded.cooldown_until)",
                (provider, until),
            )

    def heads(self, webhook_ids: list[str]) -> list[PendingDelivery]:
        """Only the oldest pending event per active endpoint can be attempted."""
        result = []
        for webhook_id in webhook_ids:
            endpoint = self.connection.execute(
                "SELECT paused, cooldown_until FROM endpoint_state WHERE webhook_id = ?",
                (webhook_id,),
            ).fetchone()
            if endpoint is not None and endpoint["paused"]:
                continue
            row = self.connection.execute(
                "SELECT d.*, e.payload,m.desired,m.published,m.reminder_from,"
                "m.message_id,m.channel_id,m.guild_id FROM deliveries d "
                "JOIN events e ON e.identity = d.event_identity "
                "LEFT JOIN forecast_messages m ON m.delivery_id=d.id "
                "WHERE d.webhook_id = ? AND d.status = 'pending' AND d.superseded_by IS NULL "
                "ORDER BY e.announced_at, d.id LIMIT 1",
                (webhook_id,),
            ).fetchone()
            if row is not None:
                reminder = row["reminder_from"] is not None
                payload = row["published"] if reminder else row["desired"] or row["payload"]
                previous = row["reminder_from"] if reminder else row["published"]
                result.append(
                    PendingDelivery(
                        id=row["id"],
                        webhook_id=webhook_id,
                        event=replace(
                            ResetEvent.from_dict(json.loads(payload)),
                            occurrence_id=row["occurrence_id"],
                        ),
                        message=MessageRef(row["message_id"], row["channel_id"], row["guild_id"])
                        if row["message_id"]
                        else None,
                        previous=ResetEvent.from_dict(json.loads(previous)) if previous else None,
                        reminder=reminder,
                        detected_at=row["detected_at"],
                        attempts=row["attempts"],
                        due_at=max(
                            row["next_attempt_at"], endpoint["cooldown_until"] if endpoint else 0
                        ),
                    )
                )
        return result

    def advance(self, delivery: PendingDelivery, result: SendResult, cooldown: float) -> None:
        """Checkpoint a Discord operation before attempting the next HTTP request."""
        message = result.message
        payload = json.dumps(delivery.event.to_dict())
        with self.connection:
            if result.missing:
                self.connection.execute(
                    "UPDATE forecast_messages SET message_id=NULL,channel_id=NULL,guild_id=NULL,"
                    "published=NULL,reminder_from=NULL WHERE delivery_id=?",
                    (delivery.id,),
                )
                pending = True
            else:
                assert message is not None
                previous = delivery.previous
                pending = delivery.window_changed
                self.connection.execute(
                    "INSERT INTO forecast_messages(delivery_id,message_id,channel_id,guild_id,"
                    "published,desired,reminder_from) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(delivery_id) DO UPDATE SET message_id=excluded.message_id,"
                    "channel_id=excluded.channel_id,guild_id=excluded.guild_id,"
                    "published=excluded.published,reminder_from=excluded.reminder_from",
                    (
                        delivery.id,
                        message.message_id,
                        message.channel_id,
                        message.guild_id,
                        payload,
                        payload,
                        json.dumps(previous.to_dict()) if previous and pending else None,
                    ),
                )
            self._finish_step(delivery.id, delivery.webhook_id, cooldown, pending)

    def _finish_step(
        self, delivery_id: int, webhook_id: str, cooldown: float, pending: bool
    ) -> None:
        self.connection.execute(
            "UPDATE deliveries SET status=?, attempts=CASE WHEN ? THEN 0 ELSE attempts+1 END,"
            "last_error=NULL,next_attempt_at=0 WHERE id=?",
            ("pending" if pending else "delivered", pending, delivery_id),
        )
        self._endpoint(webhook_id, False, None, cooldown)

    def delivered(self, delivery_id: int, webhook_id: str, cooldown_until: float = 0) -> None:
        with self.connection:
            reminder = self.connection.execute(
                "UPDATE forecast_messages SET reminder_from=NULL WHERE delivery_id=? "
                "AND reminder_from IS NOT NULL RETURNING desired,published",
                (delivery_id,),
            ).fetchone()
            if reminder and reminder["desired"] != reminder["published"]:
                self._finish_step(delivery_id, webhook_id, cooldown_until, True)
                return
            self.connection.execute(
                "UPDATE deliveries SET status = 'delivered', attempts = attempts + 1, "
                "last_error = NULL WHERE id = ?",
                (delivery_id,),
            )
            self._endpoint(webhook_id, False, None, cooldown_until)

    def failed(
        self, delivery_id: int, webhook_id: str, reason: str, retry_at: float | None
    ) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE deliveries SET attempts = attempts + 1, last_error = ?, "
                "next_attempt_at = ? WHERE id = ?",
                (reason, retry_at or 0, delivery_id),
            )
            self._endpoint(webhook_id, retry_at is None, reason, retry_at or 0)

    def _endpoint(
        self, webhook_id: str, paused: bool, reason: str | None, cooldown_until: float
    ) -> None:
        self.connection.execute(
            "INSERT INTO endpoint_state(webhook_id, paused, reason, cooldown_until) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(webhook_id) DO UPDATE SET "
            "paused = excluded.paused, reason = excluded.reason, "
            "cooldown_until = excluded.cooldown_until",
            (webhook_id, int(paused), reason, cooldown_until),
        )

    def retry_failed(self, webhook_ids: list[str], now: float) -> int:
        resumed = 0
        with self.connection:
            for webhook_id in webhook_ids:
                changed = self.connection.execute(
                    "UPDATE endpoint_state SET paused = 0, reason = NULL, cooldown_until = 0 "
                    "WHERE webhook_id = ? AND paused = 1",
                    (webhook_id,),
                ).rowcount
                if changed:
                    self.connection.execute(
                        "UPDATE deliveries SET next_attempt_at = ? "
                        "WHERE webhook_id = ? AND status = 'pending' AND superseded_by IS NULL",
                        (now, webhook_id),
                    )
                    resumed += 1
        return resumed

    def pending_count(self, webhook_ids: list[str]) -> int:
        return sum(
            self.connection.execute(
                "SELECT COUNT(*) FROM deliveries WHERE webhook_id = ? "
                "AND status = 'pending' AND superseded_by IS NULL",
                (webhook_id,),
            ).fetchone()[0]
            for webhook_id in webhook_ids
        )
