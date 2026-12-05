from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from feeder.fakes import FakeBandcampGateway, FakeSongkickGateway
from feeder.models import CollectionItem, FeedItem, FollowingItem, Supporter
from feeder.service import FeederService

from tests.conftest import collection_item, make_album, make_artist


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


def fixture(clock, config):
    alpha = make_artist(1, "Alpha")
    beta = make_artist(2, "Beta")
    delta = make_artist(3, "Delta")
    blocked = make_artist(4, "Blocked")
    a1 = make_album(
        10, alpha, tags=["ambient", "dub"],
        tracks=[(100, "Owned One", "https://cdn/100.mp3")],
        release_date=clock() - timedelta(days=30),
    )
    a2 = make_album(
        11, alpha, tags=["ambient", "dub"],
        tracks=[(101, "Owned Two", "https://cdn/101.mp3")],
        release_date=clock() - timedelta(days=20),
    )
    a3 = make_album(
        12, alpha, tags=["ambient", "techno"],
        tracks=[(102, "Deep Cut", "https://cdn/102.mp3")],
        release_date=clock() - timedelta(days=10),
    )
    no_stream = make_album(
        13, alpha, tags=["ambient"],
        tracks=[(103, "Hidden", None)],
        release_date=clock() - timedelta(days=5),
    )
    b1 = make_album(
        20, beta, tags=["ambient"],
        tracks=[(200, "Followed", "https://cdn/200.mp3")],
        release_date=clock() - timedelta(days=3),
    )
    d1 = make_album(
        30, delta, tags=["ambient", "dub"],
        tracks=[(300, "Fan Pick", "https://cdn/300.mp3")],
        release_date=clock() - timedelta(days=2),
    )
    e1 = make_album(
        40, blocked, tags=["ambient"],
        tracks=[(400, "Blocked Pick", "https://cdn/400.mp3")],
        release_date=clock() - timedelta(days=1),
    )
    gateway = FakeBandcampGateway(
        artists={a.external_id: a for a in (alpha, beta, delta, blocked)},
        albums={a.external_id: a for a in (a1, a2, a3, no_stream, b1, d1, e1)},
        collection=[collection_item(a1), collection_item(a2)],
        following=[FollowingItem(band_id=2, name=beta.name, url=beta.url)],
        artist_releases={
            1: [
                FeedItem("discography", "album", 12, 1, alpha.name, a3.title,
                         release_date=a3.release_date),
                FeedItem("discography", "album", 13, 1, alpha.name, no_stream.title,
                         release_date=no_stream.release_date),
            ],
            2: [
                FeedItem("discography", "album", 20, 2, beta.name, b1.title,
                         release_date=b1.release_date),
            ],
        },
        supporters={
            10: [Supporter(50, "Fan A"), Supporter(51, "Fan B")],
            11: [Supporter(50, "Fan A"), Supporter(51, "Fan B")],
        },
        fan_collections={
            50: [collection_item(d1), collection_item(e1)],
            51: [collection_item(d1)],
        },
    )
    gateway.tracks = {
        track.external_id: track
        for album in gateway.albums.values()
        for track in album.tracks
    }
    return gateway, FakeSongkickGateway()


def service_for(db, clock, config, gateway, songkick):
    return FeederService(db, config, gateway, songkick, clock=clock)


@pytest.mark.asyncio
async def test_mixtape_collects_all_sources_and_reasons(db, config):
    clock = Clock(datetime(2026, 6, 1, tzinfo=timezone.utc))
    gateway, songkick = fixture(clock, config)
    service = service_for(db, clock, config, gateway, songkick)
    await service.sync_library()
    result = await service.generate_mixtape()
    assert result["emitted"] >= 3
    events = db.list_events("mixtape.track_suggested")
    assert all(event["payload"]["source"] == "mixtape" for event in events)
    reasons = {event["payload"]["recommendation_reason"]["type"] for event in events}
    assert {"catalog_deep_dive", "followed_only", "fan_overlap"} <= reasons
    fan = next(
        event for event in events
        if event["payload"]["recommendation_reason"]["type"] == "fan_overlap"
    )
    assert fan["payload"]["recommendation_reason"]["shared_items"] == 2
    assert fan["payload"]["recommendation_reason"]["matched_tags"]
    assert fan["payload"]["track"]["streaming_url"]


@pytest.mark.asyncio
async def test_mixtape_hard_exclusions(db, config):
    clock = Clock(datetime(2026, 6, 1, tzinfo=timezone.utc))
    gateway, songkick = fixture(clock, config)
    service = service_for(db, clock, config, gateway, songkick)
    await service.sync_library()
    service.block_artist("bc_artist_4", "test")
    await service.generate_mixtape()
    ids = {event["entity_id"] for event in db.list_events("mixtape.track_suggested")}
    assert "bc_track_100" not in ids  # owned track
    assert "bc_track_101" not in ids  # owned track
    assert "bc_track_103" not in ids  # no streaming URL
    assert "bc_track_400" not in ids  # blocked artist
    assert "bc_track_102" in ids
    assert "bc_track_300" in ids


@pytest.mark.asyncio
async def test_mixtape_cooldown_is_90_days(db, config):
    clock = Clock(datetime(2026, 6, 1, tzinfo=timezone.utc))
    gateway, songkick = fixture(clock, config)
    service = service_for(db, clock, config, gateway, songkick)
    await service.sync_library()
    await service.generate_mixtape()
    first = len(db.list_events("mixtape.track_suggested"))
    assert first > 0

    clock.value += timedelta(days=89)
    await service.generate_mixtape()
    assert len(db.list_events("mixtape.track_suggested")) == first

    clock.value += timedelta(days=2)
    await service.generate_mixtape()
    assert len(db.list_events("mixtape.track_suggested")) > first


@pytest.mark.asyncio
async def test_mixtape_fan_overlap_requires_two_shared_albums(db, config):
    clock = Clock(datetime(2026, 6, 1, tzinfo=timezone.utc))
    gateway, songkick = fixture(clock, config)
    gateway.supporters[10] = [Supporter(50, "Fan A")]
    gateway.supporters[11] = []
    service = service_for(db, clock, config, gateway, songkick)
    await service.sync_library()
    await service.generate_mixtape()
    reasons = [
        event["payload"]["recommendation_reason"]["type"]
        for event in db.list_events("mixtape.track_suggested")
    ]
    assert "fan_overlap" not in reasons


@pytest.mark.asyncio
async def test_blocked_fan_is_excluded(db, config):
    clock = Clock(datetime(2026, 6, 1, tzinfo=timezone.utc))
    gateway, songkick = fixture(clock, config)
    service = service_for(db, clock, config, gateway, songkick)
    db.block_fan(50, "test")
    await service.sync_library()
    await service.generate_mixtape()
    reasons = [
        event["payload"]["recommendation_reason"]["type"]
        for event in db.list_events("mixtape.track_suggested")
    ]
    # Fan B still qualifies with two shared albums, so fan_overlap remains, but
    # fan A's collection is not consulted. Use a unique track to prove it.
    assert "fan_overlap" in reasons
    assert all(call != ("get_fan_collection", 50) for call in gateway.calls)
