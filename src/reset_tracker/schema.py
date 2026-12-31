"""SQLite schema and transactional upgrades."""

import json
import sqlite3
from collections.abc import Callable

from .models import ResetEvent

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    identity TEXT PRIMARY KEY,
    announced_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reset_occurrences (
    id TEXT PRIMARY KEY,
    anchor_at TEXT NOT NULL,
    scope TEXT NOT NULL,
    representative_identity TEXT NOT NULL REFERENCES events(identity),
    reset_id TEXT,
    reset_source TEXT,
    effective_at TEXT
);
CREATE INDEX IF NOT EXISTS occurrence_scope ON reset_occurrences(scope, anchor_at);
CREATE TABLE IF NOT EXISTS reset_sources (
    event_identity TEXT PRIMARY KEY REFERENCES events(identity),
    occurrence_id TEXT NOT NULL REFERENCES reset_occurrences(id)
);
CREATE TABLE IF NOT EXISTS provider_state (
    provider TEXT PRIMARY KEY,
    cooldown_until REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS endpoint_state (
    webhook_id TEXT PRIMARY KEY,
    paused INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    cooldown_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    event_identity TEXT NOT NULL REFERENCES events(identity),
    webhook_id TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'delivered')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    occurrence_id TEXT REFERENCES reset_occurrences(id),
    superseded_by INTEGER REFERENCES deliveries(id),
    UNIQUE(event_identity, webhook_id)
);
CREATE INDEX IF NOT EXISTS pending_deliveries ON deliveries(webhook_id, status);
CREATE TABLE IF NOT EXISTS forecast_messages (
    delivery_id INTEGER PRIMARY KEY REFERENCES deliveries(id),
    message_id TEXT,
    channel_id TEXT,
    guild_id TEXT,
    published TEXT,
    desired TEXT NOT NULL,
    reminder_from TEXT
);
"""


def initialize(
    connection: sqlite3.Connection, associate: Callable[[str, ResetEvent], object]
) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1, 2, 3):
        raise sqlite3.DatabaseError("unsupported database version")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = FULL")
    connection.executescript(_SCHEMA)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if version < 2:
            _migrate_occurrences(connection, associate)
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS occurrence_delivery "
            "ON deliveries(occurrence_id, webhook_id) "
            "WHERE occurrence_id IS NOT NULL AND superseded_by IS NULL"
        )
        connection.execute("PRAGMA user_version = 3")


def _migrate_occurrences(
    connection: sqlite3.Connection, associate: Callable[[str, ResetEvent], object]
) -> None:
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(deliveries)")}
    if "occurrence_id" not in columns:
        connection.execute(
            "ALTER TABLE deliveries ADD COLUMN occurrence_id TEXT REFERENCES reset_occurrences(id)"
        )
    if "superseded_by" not in columns:
        connection.execute(
            "ALTER TABLE deliveries ADD COLUMN superseded_by INTEGER REFERENCES deliveries(id)"
        )
    rows = connection.execute(
        "SELECT identity, payload FROM events ORDER BY announced_at, identity"
    ).fetchall()
    for row in rows:
        event = ResetEvent.from_dict(json.loads(row["payload"]))
        if event.kind == "confirmed":
            associate(row["identity"], event)
    connection.execute(
        "UPDATE deliveries SET occurrence_id = "
        "(SELECT occurrence_id FROM reset_sources "
        "WHERE event_identity = deliveries.event_identity)"
    )
    duplicates = connection.execute(
        "SELECT occurrence_id, webhook_id FROM deliveries WHERE occurrence_id IS NOT NULL "
        "GROUP BY occurrence_id, webhook_id HAVING COUNT(*) > 1"
    ).fetchall()
    for group in duplicates:
        winner = connection.execute(
            "SELECT id FROM deliveries WHERE occurrence_id = ? AND webhook_id = ? "
            "ORDER BY (status = 'delivered') DESC, id LIMIT 1",
            (group["occurrence_id"], group["webhook_id"]),
        ).fetchone()["id"]
        # Keep all historical attempts and accepted messages. Duplicate rows
        # remain available for audit but no longer participate in dispatch.
        connection.execute(
            "UPDATE deliveries SET superseded_by = ? "
            "WHERE occurrence_id = ? AND webhook_id = ? AND id != ?",
            (winner, group["occurrence_id"], group["webhook_id"], winner),
        )
