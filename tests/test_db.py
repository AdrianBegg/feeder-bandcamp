from __future__ import annotations

from datetime import datetime, timezone

from feeder.db import Database


def test_schema_and_event_envelope(db):
    event = db.append_event(
        feed_name="music.released",
        event_type="track_published",
        entity_id="bc_track_1",
        payload={"title": "Hello"},
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    assert event["seq_id"] == 1
    assert event["timestamp"] == "2026-01-01T00:00:00Z"
    assert set(event) == {
        "seq_id",
        "feed_name",
        "event_type",
        "entity_id",
        "timestamp",
        "payload",
    }
    assert db.list_events("music.released")[0]["payload"] == {
        "service": "bandcamp-feeder",
        "title": "Hello",
    }


def test_events_are_ordered_and_paginated(db):
    for index in range(5):
        db.append_event(
            feed_name="artist.updated",
            event_type="artist_added",
            entity_id=f"bc_artist_{index}",
            payload={"n": index},
        )
    page = db.list_events("artist.updated", after_seq=1, limit=2)
    assert [event["seq_id"] for event in page] == [2, 3]
    page2 = db.list_events("artist.updated", after_seq=page[-1]["seq_id"], limit=2)
    assert [event["seq_id"] for event in page2] == [4, 5]


def test_library_and_seed_artist_math(db):
    for artist_id in (1, 2, 3, 4):
        db.upsert_entity(
            entity_id=f"bc_artist_{artist_id}",
            kind="artist",
            external_id=artist_id,
            metadata={"name": f"Artist {artist_id}"},
            content_hash="x",
        )
    db.upsert_entity(
        entity_id="bc_album_10",
        kind="album",
        external_id=10,
        metadata={"performers": ["bc_artist_1", "bc_artist_2"]},
        content_hash="y",
    )
    db.upsert_entity(
        entity_id="bc_album_11",
        kind="album",
        external_id=11,
        metadata={"performers": ["bc_artist_3"]},
        content_hash="z",
    )
    db.set_library_state("bc_album_10", "collected")
    db.set_library_state("bc_album_11", "wishlisted")
    db.set_library_state("bc_artist_4", "following")
    assert db.seed_artist_ids() == {
        "bc_artist_1",
        "bc_artist_2",
        "bc_artist_3",
        "bc_artist_4",
    }
    db.set_library_state("bc_artist_2", "blocked")
    assert db.seed_artist_ids() == {"bc_artist_1", "bc_artist_3", "bc_artist_4"}

    # Followed artists can never be pre-orders, and only albums/tracks may
    # appear in a pre-order scan.
    db.set_library_state("bc_artist_4", "following", is_preorder=True)
    assert db.get_library_item("bc_artist_4")["is_preorder"] == 0
    assert db.list_preorders() == []


def test_blocked_fans_and_cursor(db):
    db.block_fan(12, "noise")
    assert db.blocked_fan_ids() == {"12"}
    db.unblock_fan(12)
    assert db.blocked_fan_ids() == set()
    db.set_cursor("bc_collection", "token")
    assert db.get_cursor("bc_collection")["cursor_token"] == "token"


def test_memory_database_is_shared():
    db = Database(":memory:")
    db.append_event(
        feed_name="x",
        event_type="y",
        entity_id="z",
        payload={},
    )
    assert db.list_events("x")[0]["event_type"] == "y"
    db.close()


def test_performance_ticket_metadata_is_merged_into_feed(db):
    db.append_event(
        feed_name="performance.announced",
        event_type="performance_announced",
        entity_id="bc_artist_1",
        payload={"songkick_event_id": "42", "artist": "REZN", "city": "Berlin"},
    )
    db.upsert_performance_ticket(
        "42",
        price="€25.75",
        price_amount=25.75,
        price_currency="EUR",
        ticket_url="https://link.dice.fm/example",
        ticket_vendor="DICE",
    )
    event = db.list_events("performance.announced")[0]
    assert event["payload"]["price"] == "€25.75"
    assert event["payload"]["ticket_url"] == "https://link.dice.fm/example"
    assert event["payload"]["ticket_vendor"] == "DICE"
