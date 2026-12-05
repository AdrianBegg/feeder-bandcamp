"""SQLite persistence for entities, library state, cursors, and feed events."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .models import iso, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    external_id TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    songkick_url TEXT,
    songkick_checked_at DATETIME,
    first_seen_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS user_library (
    entity_id TEXT PRIMARY KEY REFERENCES entities(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    is_preorder BOOLEAN DEFAULT 0,
    synced_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS blocked_fans (
    fan_id TEXT PRIMARY KEY,
    reason TEXT,
    blocked_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS feed_events (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_name TEXT NOT NULL,
    event_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_cursors (
    source_key TEXT PRIMARY KEY,
    cursor_token TEXT,
    last_run_at DATETIME NOT NULL
);

CREATE TABLE IF NOT EXISTS performance_tickets (
    event_id TEXT PRIMARY KEY,
    price TEXT,
    price_amount REAL,
    price_currency TEXT,
    ticket_url TEXT,
    ticket_vendor TEXT,
    updated_at DATETIME NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entities_type ON entities(type);
CREATE INDEX IF NOT EXISTS idx_library_state ON user_library(state);
CREATE INDEX IF NOT EXISTS idx_feed_name_seq ON feed_events(feed_name, seq_id);
CREATE INDEX IF NOT EXISTS idx_feed_entity ON feed_events(entity_id, feed_name);
CREATE INDEX IF NOT EXISTS idx_feed_created ON feed_events(created_at);
"""


class Database:
    """Small synchronous SQLite wrapper.

    One connection is opened per operation. WAL mode lets the API and the
    scheduler read concurrently without blocking each other.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._memory = self.path in {":memory:", ""}
        self._anchor: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        if self._memory:
            self._dsn = f"file:feeder-{id(self)}?mode=memory&cache=shared"
            self._anchor = sqlite3.connect(self._dsn, uri=True, check_same_thread=False)
            self._anchor.row_factory = sqlite3.Row
        else:
            resolved = Path(self.path)
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self._dsn = str(resolved)
        self.initialize()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(
                self._dsn, uri=self._memory, timeout=30, check_same_thread=False
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            if not self._memory:
                conn.execute("PRAGMA journal_mode=WAL")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def initialize(self) -> None:
        with self.connection() as conn:
            conn.executescript(SCHEMA)
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(entities)").fetchall()
            }
            if "first_seen_at" not in columns:
                conn.execute("ALTER TABLE entities ADD COLUMN first_seen_at DATETIME")
                conn.execute(
                    "UPDATE entities SET first_seen_at = updated_at "
                    "WHERE first_seen_at IS NULL"
                )
            # Older builds could mark followed artists as pre-orders; only
            # collected/wishlisted albums and tracks can unlock.
            conn.execute(
                "UPDATE user_library SET is_preorder = 0 "
                "WHERE state IN ('following', 'blocked')"
            )

    def close(self) -> None:
        if self._anchor is not None:
            self._anchor.close()
            self._anchor = None

    # ------------------------------------------------------------------
    # Entities
    # ------------------------------------------------------------------
    def get_entity(self, entity_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM entities WHERE id = ?", (entity_id,)
            ).fetchone()
        return self._entity_row(row)

    def get_entities(self, entity_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(entity_ids))
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM entities WHERE id IN ({placeholders})", ids
            ).fetchall()
        return {row["id"]: self._entity_row(row) for row in rows if row}

    def list_entities(self, kind: str | None = None) -> list[dict[str, Any]]:
        with self.connection() as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM entities WHERE type = ? ORDER BY id", (kind,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM entities ORDER BY id").fetchall()
        return [self._entity_row(row) for row in rows if row]

    def upsert_entity(
        self,
        *,
        entity_id: str,
        kind: str,
        external_id: str | int,
        metadata: dict[str, Any],
        content_hash: str,
        songkick_url: str | None = None,
        songkick_checked_at: datetime | None = None,
        now: datetime | None = None,
    ) -> None:
        timestamp = iso(now or utcnow())
        payload = json.dumps(metadata, sort_keys=True, separators=(",", ":"))
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO entities (
                    id, type, external_id, metadata_json, content_hash,
                    songkick_url, songkick_checked_at, first_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    type = excluded.type,
                    external_id = excluded.external_id,
                    metadata_json = excluded.metadata_json,
                    content_hash = excluded.content_hash,
                    songkick_url = COALESCE(excluded.songkick_url, entities.songkick_url),
                    songkick_checked_at = COALESCE(
                        excluded.songkick_checked_at, entities.songkick_checked_at
                    ),
                    updated_at = excluded.updated_at
                """,
                (
                    entity_id,
                    kind,
                    str(external_id),
                    payload,
                    content_hash,
                    songkick_url,
                    iso(songkick_checked_at),
                    timestamp,
                    timestamp,
                ),
            )

    def set_songkick_resolution(
        self,
        entity_id: str,
        songkick_url: str | None,
        checked_at: datetime | None = None,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                "UPDATE entities SET songkick_url = ?, songkick_checked_at = ? "
                "WHERE id = ?",
                (songkick_url, iso(checked_at or utcnow()), entity_id),
            )

    def entity_count(self) -> dict[str, int]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT type, COUNT(*) AS count FROM entities GROUP BY type"
            ).fetchall()
        return {row["type"]: row["count"] for row in rows}

    @staticmethod
    def _entity_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        try:
            data["metadata"] = json.loads(data.pop("metadata_json"))
        except (TypeError, ValueError):
            data["metadata"] = {}
        return data

    # ------------------------------------------------------------------
    # User library
    # ------------------------------------------------------------------
    def set_library_state(
        self,
        entity_id: str,
        state: str,
        *,
        is_preorder: bool | None = None,
        synced_at: datetime | None = None,
    ) -> None:
        if state not in {"collected", "wishlisted", "following", "blocked"}:
            raise ValueError(f"invalid library state: {state}")
        if state in {"following", "blocked"}:
            is_preorder = False
        timestamp = iso(synced_at or utcnow())
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO user_library (entity_id, state, is_preorder, synced_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    state = excluded.state,
                    is_preorder = COALESCE(?, user_library.is_preorder),
                    synced_at = excluded.synced_at
                """,
                (
                    entity_id,
                    state,
                    1 if is_preorder else 0,
                    timestamp,
                    (1 if is_preorder else 0) if is_preorder is not None else None,
                ),
            )

    def get_library_item(self, entity_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM user_library WHERE entity_id = ?", (entity_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_library(
        self, states: Iterable[str] | None = None, *, preorders_only: bool = False
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if states is not None:
            values = list(states)
            if not values:
                return []
            clauses.append(f"state IN ({','.join('?' for _ in values)})")
            params.extend(values)
        if preorders_only:
            clauses.append("is_preorder = 1")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM user_library" + where + " ORDER BY synced_at DESC",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_preorders(self) -> list[dict[str, Any]]:
        """Only owned/wishlisted releases can be pre-orders, never artists."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT l.* FROM user_library l
                JOIN entities e ON e.id = l.entity_id
                WHERE l.is_preorder = 1
                  AND l.state IN ('collected', 'wishlisted')
                  AND e.type IN ('album', 'track')
                ORDER BY l.synced_at DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_library_item(self, entity_id: str) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM user_library WHERE entity_id = ?", (entity_id,))

    def blocked_artist_ids(self) -> set[str]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT entity_id FROM user_library WHERE state = 'blocked'"
            ).fetchall()
        return {row["entity_id"] for row in rows}

    def seed_artist_ids(self) -> set[str]:
        """Compute (C ∪ W ∪ F) \\ B from the current library snapshot."""
        blocked = self.blocked_artist_ids()
        seeds: set[str] = set()
        for row in self.list_library({"collected", "wishlisted", "following"}):
            entity = self.get_entity(row["entity_id"])
            if not entity:
                continue
            metadata = entity["metadata"]
            if entity["type"] == "artist":
                seeds.add(entity["id"])
                continue
            performers = metadata.get("performers") or []
            if not performers and metadata.get("artist_id"):
                performers = [metadata["artist_id"]]
            seeds.update(value for value in performers if value)
        return seeds - blocked

    def library_counts(self) -> dict[str, int]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS count FROM user_library GROUP BY state"
            ).fetchall()
        return {row["state"]: row["count"] for row in rows}

    # ------------------------------------------------------------------
    # Blocked fans
    # ------------------------------------------------------------------
    def block_fan(self, fan_id: str | int, reason: str | None = None) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO blocked_fans (fan_id, reason, blocked_at)
                VALUES (?, ?, ?)
                ON CONFLICT(fan_id) DO UPDATE SET
                    reason = COALESCE(excluded.reason, blocked_fans.reason)
                """,
                (str(fan_id), reason, iso(utcnow())),
            )

    def unblock_fan(self, fan_id: str | int) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM blocked_fans WHERE fan_id = ?", (str(fan_id),))

    def list_blocked_fans(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM blocked_fans ORDER BY blocked_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def blocked_fan_ids(self) -> set[str]:
        return {row["fan_id"] for row in self.list_blocked_fans()}

    # ------------------------------------------------------------------
    # Feed events
    # ------------------------------------------------------------------
    def append_event(
        self,
        *,
        feed_name: str,
        event_type: str,
        entity_id: str,
        payload: dict[str, Any],
        created_at: datetime | None = None,
    ) -> dict[str, Any]:
        timestamp = iso(created_at or utcnow())
        payload = {"service": "bandcamp-feeder", **payload}
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO feed_events
                    (feed_name, event_type, entity_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (feed_name, event_type, entity_id, payload_json, timestamp),
            )
            seq_id = int(cursor.lastrowid or 0)
        return {
            "seq_id": seq_id,
            "feed_name": feed_name,
            "event_type": event_type,
            "entity_id": entity_id,
            "timestamp": timestamp,
            "payload": payload,
        }

    def list_events(
        self, feed_name: str, *, after_seq: int = 0, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM feed_events
                WHERE feed_name = ? AND seq_id > ?
                ORDER BY seq_id ASC
                LIMIT ?
                """,
                (feed_name, after_seq, limit),
            ).fetchall()
        events = [self._event_row(row) for row in rows]
        return self._attach_performance_tickets(events)

    def list_all_events(
        self, *, after_seq: int = 0, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM feed_events WHERE seq_id > ? "
                "ORDER BY seq_id ASC LIMIT ?",
                (after_seq, limit),
            ).fetchall()
        events = [self._event_row(row) for row in rows]
        return self._attach_performance_tickets(events)

    def event_exists(
        self,
        *,
        feed_name: str,
        entity_id: str | None = None,
        event_type: str | None = None,
    ) -> bool:
        clauses = ["feed_name = ?"]
        params: list[Any] = [feed_name]
        if entity_id is not None:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        with self.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM feed_events WHERE " + " AND ".join(clauses) + " LIMIT 1",
                params,
            ).fetchone()
        return row is not None

    def performance_exists(self, songkick_event_id: str) -> bool:
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM feed_events
                WHERE feed_name = 'performance.announced'
                  AND json_extract(payload_json, '$.songkick_event_id') = ?
                LIMIT 1
                """,
                (songkick_event_id,),
            ).fetchone()
        return row is not None

    def upsert_performance_ticket(
        self,
        event_id: str,
        *,
        price: str | None = None,
        price_amount: float | None = None,
        price_currency: str | None = None,
        ticket_url: str | None = None,
        ticket_vendor: str | None = None,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO performance_tickets
                    (event_id, price, price_amount, price_currency,
                     ticket_url, ticket_vendor, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    price = COALESCE(excluded.price, performance_tickets.price),
                    price_amount = COALESCE(
                        excluded.price_amount, performance_tickets.price_amount
                    ),
                    price_currency = COALESCE(
                        excluded.price_currency, performance_tickets.price_currency
                    ),
                    ticket_url = COALESCE(
                        excluded.ticket_url, performance_tickets.ticket_url
                    ),
                    ticket_vendor = COALESCE(
                        excluded.ticket_vendor, performance_tickets.ticket_vendor
                    ),
                    updated_at = excluded.updated_at
                """,
                (
                    event_id,
                    price,
                    price_amount,
                    price_currency,
                    ticket_url,
                    ticket_vendor,
                    iso(utcnow()),
                ),
            )

    def get_performance_ticket(self, event_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM performance_tickets WHERE event_id = ?", (event_id,)
            ).fetchone()
        return dict(row) if row else None

    def _attach_performance_tickets(
        self, events: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        performance_events = [
            event
            for event in events
            if event["feed_name"] == "performance.announced"
        ]
        if not performance_events:
            return events
        event_ids = {
            str(event["payload"].get("songkick_event_id"))
            for event in performance_events
            if event["payload"].get("songkick_event_id")
        }
        if not event_ids:
            return events
        placeholders = ",".join("?" for _ in event_ids)
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM performance_tickets WHERE event_id IN ({placeholders})",
                tuple(event_ids),
            ).fetchall()
        tickets = {row["event_id"]: dict(row) for row in rows}
        for event in performance_events:
            ticket = tickets.get(str(event["payload"].get("songkick_event_id")))
            if not ticket:
                continue
            for key in (
                "price",
                "price_amount",
                "price_currency",
                "ticket_url",
                "ticket_vendor",
            ):
                if ticket.get(key) is not None:
                    event["payload"][key] = ticket[key]
        return events

    def recent_track_ids(
        self, feed_name: str, days: int, *, now: datetime | None = None
    ) -> set[str]:
        cutoff = iso((now or utcnow()) - timedelta(days=days))
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT entity_id FROM feed_events
                WHERE feed_name = ? AND created_at >= ?
                """,
                (feed_name, cutoff),
            ).fetchall()
        return {row["entity_id"] for row in rows}

    def recent_mixtape_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM feed_events
                WHERE feed_name = 'mixtape.track_suggested'
                ORDER BY seq_id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._event_row(row) for row in rows]

    def event_counts(self) -> dict[str, int]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT feed_name, COUNT(*) AS count FROM feed_events "
                "GROUP BY feed_name"
            ).fetchall()
        return {row["feed_name"]: row["count"] for row in rows}

    def last_event_at(self) -> str | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT created_at FROM feed_events ORDER BY seq_id DESC LIMIT 1"
            ).fetchone()
        return row["created_at"] if row else None

    @staticmethod
    def _event_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            payload = json.loads(data.pop("payload_json"))
        except (TypeError, ValueError):
            payload = {}
        payload.setdefault("service", "bandcamp-feeder")
        return {
            "seq_id": data["seq_id"],
            "feed_name": data["feed_name"],
            "event_type": data["event_type"],
            "entity_id": data["entity_id"],
            "timestamp": data["created_at"],
            "payload": payload,
        }

    # ------------------------------------------------------------------
    # Cursors
    # ------------------------------------------------------------------
    def set_cursor(
        self, source_key: str, cursor_token: str | None, *, run_at: datetime | None = None
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO sync_cursors (source_key, cursor_token, last_run_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    cursor_token = excluded.cursor_token,
                    last_run_at = excluded.last_run_at
                """,
                (source_key, cursor_token, iso(run_at or utcnow())),
            )

    def get_cursor(self, source_key: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sync_cursors WHERE source_key = ?", (source_key,)
            ).fetchone()
        return dict(row) if row else None

    def list_cursors(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_cursors ORDER BY source_key"
            ).fetchall()
        return [dict(row) for row in rows]
