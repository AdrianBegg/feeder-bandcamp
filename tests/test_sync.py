from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from feeder.fakes import FakeBandcampGateway, FakeSongkickGateway
from feeder.models import CollectionItem, FeedItem, FollowingItem, PerformanceEvent
from feeder.service import FeederService

from tests.conftest import collection_item, make_album, make_artist


class Clock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self) -> datetime:
        return self.value


@pytest.fixture
def alpha():
    return make_artist(1, "Alpha", songkick_url="https://www.songkick.com/artists/10-alpha")


@pytest.fixture
def beta():
    return make_artist(2, "Beta")


@pytest.fixture
def clock():
    return Clock(datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc))


def build(alpha, beta, clock, *, targets=None):
    old = make_album(100, alpha, release_date=clock() - timedelta(days=30))
    new = make_album(
        101,
        alpha,
        release_date=clock() + timedelta(days=1),
        tracks=[(1001, "New Track", "https://cdn/new.mp3")],
    )
    beta_album = make_album(
        200,
        beta,
        release_date=clock() - timedelta(days=5),
        tracks=[(2001, "Beta Track", "https://cdn/beta.mp3")],
    )
    gateway = FakeBandcampGateway(
        artists={alpha.external_id: alpha, beta.external_id: beta},
        albums={old.external_id: old, new.external_id: new, beta_album.external_id: beta_album},
        collection=[collection_item(old)],
        following=[FollowingItem(band_id=beta.external_id, name=beta.name, url=beta.url)],
        artist_releases={alpha.external_id: [
            FeedItem(story_type="discography", item_type="album", item_id=old.external_id,
                     band_id=alpha.external_id, band_name=alpha.name, title=old.title,
                     release_date=old.release_date),
            FeedItem(story_type="discography", item_type="album", item_id=new.external_id,
                     band_id=alpha.external_id, band_name=alpha.name, title=new.title,
                     release_date=new.release_date),
        ]},
    )
    gateway.tracks = {
        track.external_id: track
        for album in gateway.albums.values()
        for track in album.tracks
    }
    songkick = FakeSongkickGateway()
    config = type("Config", (), {
        "target_locations": targets or [],
        "tag_weights": {},
        "mixtape": type("Mixtape", (), {
            "batch_size": 25, "cooldown_days": 90, "recent_albums": 20,
            "min_shared_albums": 2, "fan_overlap_boost": 0.25,
            "catalog_candidate_limit": 200,
        })(),
    })()
    return gateway, songkick, config


def service_for(db, gateway, songkick, config, clock):
    return FeederService(db, config, gateway, songkick, clock=clock)


@pytest.mark.asyncio
async def test_library_sync_emits_artist_added_and_new_release(db, alpha, beta, clock):
    gateway, songkick, config = build(alpha, beta, clock)
    service = service_for(db, gateway, songkick, config, clock)
    result = await service.sync_library()
    assert result["seed_artists"] == 2
    artist_events = db.list_events("artist.updated")
    assert {event["entity_id"] for event in artist_events} == {"bc_artist_1", "bc_artist_2"}
    assert all(event["event_type"] == "artist_added" for event in artist_events)
    sources = {event["payload"]["source"] for event in artist_events}
    assert sources == {"following", "seed_artists"}
    released = db.list_events("music.released")
    assert [event["entity_id"] for event in released] == ["bc_album_101"]
    assert released[0]["payload"]["release_type"] == "album"
    assert released[0]["payload"]["source"] == "discography"
    assert released[0]["payload"]["artist_id"] == "bc_artist_1"
    assert released[0]["payload"]["newly_streamable_track_ids"] == ["bc_track_1001"]


@pytest.mark.asyncio
async def test_profile_change_emits_only_when_monitored_fields_change(db, alpha, beta, clock):
    gateway, songkick, config = build(alpha, beta, clock)
    service = service_for(db, gateway, songkick, config, clock)
    await service.sync_library()
    assert len(db.list_events("artist.updated")) == 2

    await service._sync_seed_artists()
    assert len(db.list_events("artist.updated")) == 2

    gateway.artists[1].bio = "A changed biography"
    await service._sync_seed_artists()
    events = db.list_events("artist.updated")
    assert len(events) == 3
    changed = [event for event in events if event["event_type"] == "artist_profile_changed"]
    assert len(changed) == 1
    assert changed[0]["entity_id"] == "bc_artist_1"
    assert changed[0]["payload"]["bio"] == "A changed biography"


@pytest.mark.asyncio
async def test_fan_feed_emits_new_release_and_deduplicates(db, alpha, beta, clock):
    gateway, songkick, config = build(alpha, beta, clock)
    new = gateway.albums[101]
    gateway.artist_releases[alpha.external_id] = gateway.artist_releases[
        alpha.external_id
    ][:1]
    gateway.feed = [
        FeedItem(
            story_type="new_release",
            item_type="album",
            item_id=new.external_id,
            band_id=alpha.external_id,
            band_name=alpha.name,
            title=new.title,
            release_date=new.release_date,
        )
    ]
    service = service_for(db, gateway, songkick, config, clock)
    await service.sync_library()
    before = len(db.list_events("music.released"))
    await service.sync_fan_feed()
    after = db.list_events("music.released")
    assert len(after) == before + 1
    assert after[-1]["entity_id"] == "bc_album_101"
    await service.sync_fan_feed()
    assert len(db.list_events("music.released")) == before + 1


@pytest.mark.asyncio
async def test_preorder_unlock_transition(db, alpha, beta, clock):
    preorder = make_album(
        300,
        alpha,
        release_date=clock() + timedelta(days=10),
        tracks=[(3001, "Locked", None)],
        is_preorder=True,
    )
    gateway, songkick, config = build(alpha, beta, clock)
    gateway.albums[300] = preorder
    gateway.collection = [collection_item(preorder)]
    gateway.artist_releases[alpha.external_id] = []
    service = service_for(db, gateway, songkick, config, clock)
    await service.sync_library()
    assert db.get_library_item("bc_album_300")["is_preorder"] == 1
    assert db.list_events("music.preorder_updated") == []

    gateway.albums[300].tracks[0].streaming_url = "https://cdn/unlocked.mp3"
    gateway.albums[300].tracks[0].streaming_urls = {"mp3-128": "https://cdn/unlocked.mp3"}
    result = await service.sync_preorders()
    assert result == {"checked": 1, "unlocked": 1}
    events = db.list_events("music.preorder_updated")
    assert len(events) == 1
    assert events[0]["payload"]["source"] == "preorders"
    assert events[0]["payload"]["newly_streamable_track_ids"] == ["bc_track_3001"]
    await service.sync_preorders()
    assert len(db.list_events("music.preorder_updated")) == 1


@pytest.mark.asyncio
async def test_performance_geo_matching_dedupe_and_cache(db, alpha, beta, clock):
    gamma = make_artist(3, "Gamma")
    alpha.songkick_url = "https://www.songkick.com/artists/10-alpha"
    gateway, songkick, config = build(
        alpha,
        beta,
        clock,
        targets=[
            type("Loc", (), {"tier": "local_city", "city": "Berlin", "country": None})(),
            type("Loc", (), {"tier": "national", "country": "Germany", "city": None})(),
        ],
    )
    gateway.artists[gamma.external_id] = gamma
    gateway.following.append(FollowingItem(band_id=3, name=gamma.name, url=gamma.url))
    songkick.events[alpha.songkick_url] = [
        PerformanceEvent("1", "Berlin show", city="Berlin", country="Germany",
                         url="https://www.songkick.com/concerts/1"),
        PerformanceEvent("2", "Hamburg show", city="Hamburg", country="Germany",
                         url="https://www.songkick.com/concerts/2"),
        PerformanceEvent("3", "Paris show", city="Paris", country="France",
                         url="https://www.songkick.com/concerts/3"),
    ]
    beta_url = "https://www.songkick.com/artists/20-beta"
    songkick.search_results[beta.name.casefold()] = beta_url
    songkick.events[beta_url] = [
        PerformanceEvent("4", "Berlin beta", city="Berlin", country="Germany",
                         url="https://www.songkick.com/concerts/4"),
    ]
    service = service_for(db, gateway, songkick, config, clock)
    await service.sync_library()
    result = await service.sync_performances()
    assert result["emitted"] == 3
    events = db.list_events("performance.announced")
    tiers = sorted(event["payload"]["matched_location"]["tier"] for event in events)
    assert tiers == ["local_city", "local_city", "national"]
    assert all(event["payload"]["source"] == "songkick" for event in events)
    await service.sync_performances()
    assert len(db.list_events("performance.announced")) == 3

    # Gamma has no Songkick result: the negative result is cached.
    assert any(call == ("find_artist_url", "Gamma") for call in songkick.calls)
    before = len([c for c in songkick.calls if c == ("find_artist_url", "Gamma")])
    await service.sync_performances()
    after = len([c for c in songkick.calls if c == ("find_artist_url", "Gamma")])
    assert before == after == 1


@pytest.mark.asyncio
async def test_blocking_artist_removes_seed(db, alpha, beta, clock):
    gateway, songkick, config = build(alpha, beta, clock)
    service = service_for(db, gateway, songkick, config, clock)
    await service.sync_library()
    assert "bc_artist_1" in db.seed_artist_ids()
    service.block_artist("bc_artist_1", "test")
    assert "bc_artist_1" not in db.seed_artist_ids()
    service.unblock_artist("bc_artist_1")
    assert "bc_artist_1" in db.seed_artist_ids()


@pytest.mark.asyncio
async def test_library_sync_stops_after_repeated_upstream_failures(db, alpha, beta, clock):
    from feeder.bandcamp import BandcampError

    gateway, songkick, config = build(alpha, beta, clock)
    item = collection_item(gateway.albums[100])
    gateway.collection = [item, item, item]

    async def fail(*args, **kwargs):
        raise BandcampError("Bandcamp returned an anti-bot HTML challenge")

    gateway.get_album = fail
    service = service_for(db, gateway, songkick, config, clock)
    with pytest.raises(BandcampError, match="anti-bot"):
        await service.sync_library()
