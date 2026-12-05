"""Deterministic in-memory upstreams for tests and offline development."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .models import (
    AlbumData,
    ArtistData,
    CollectionItem,
    FeedItem,
    FollowingItem,
    PerformanceEvent,
    Supporter,
    TrackData,
)


@dataclass
class FakeBandcampGateway:
    artists: dict[int, ArtistData] = field(default_factory=dict)
    albums: dict[int, AlbumData] = field(default_factory=dict)
    tracks: dict[int, TrackData] = field(default_factory=dict)
    collection: list[CollectionItem] = field(default_factory=list)
    wishlist: list[CollectionItem] = field(default_factory=list)
    following: list[FollowingItem] = field(default_factory=list)
    feed: list[FeedItem] = field(default_factory=list)
    artist_releases: dict[int, list[FeedItem]] = field(default_factory=dict)
    supporters: dict[int, list[Supporter]] = field(default_factory=dict)
    fan_collections: dict[int, list[CollectionItem]] = field(default_factory=dict)
    search_results: dict[str, ArtistData] = field(default_factory=dict)
    calls: list[tuple[str, object]] = field(default_factory=list)
    writes: list[tuple[str, object]] = field(default_factory=list)
    closed: bool = False

    async def get_collection(self) -> list[CollectionItem]:
        self.calls.append(("get_collection", None))
        return copy.deepcopy(self.collection)

    async def get_wishlist(self) -> list[CollectionItem]:
        self.calls.append(("get_wishlist", None))
        return copy.deepcopy(self.wishlist)

    async def get_following(self) -> list[FollowingItem]:
        self.calls.append(("get_following", None))
        return copy.deepcopy(self.following)

    async def get_feed(self, older_than: int | None = None) -> list[FeedItem]:
        self.calls.append(("get_feed", older_than))
        return copy.deepcopy(self.feed)

    async def get_album(self, album_id: int, band_id: int | None = None) -> AlbumData:
        self.calls.append(("get_album", album_id))
        if album_id not in self.albums:
            raise KeyError(f"unknown album {album_id}")
        return copy.deepcopy(self.albums[album_id])

    async def get_track(self, track_id: int, band_id: int | None = None) -> TrackData:
        self.calls.append(("get_track", track_id))
        if track_id in self.tracks:
            return copy.deepcopy(self.tracks[track_id])
        for album in self.albums.values():
            for track in album.tracks:
                if track.external_id == track_id:
                    return copy.deepcopy(track)
        raise KeyError(f"unknown track {track_id}")

    async def get_artist(self, artist_id: int) -> ArtistData:
        self.calls.append(("get_artist", artist_id))
        if artist_id not in self.artists:
            raise KeyError(f"unknown artist {artist_id}")
        return copy.deepcopy(self.artists[artist_id])

    async def get_artist_releases(self, artist_id: int) -> list[FeedItem]:
        self.calls.append(("get_artist_releases", artist_id))
        if artist_id in self.artist_releases:
            return copy.deepcopy(self.artist_releases[artist_id])
        releases = []
        for album in self.albums.values():
            if album.artist.external_id == artist_id:
                releases.append(
                    FeedItem(
                        story_type="discography",
                        item_type="album",
                        item_id=album.external_id,
                        band_id=artist_id,
                        band_name=album.artist.name,
                        title=album.title,
                        url=album.url,
                        art_url=album.artwork_url,
                        release_date=album.release_date,
                    )
                )
        return releases

    async def search_artist(self, name: str) -> ArtistData | None:
        self.calls.append(("search_artist", name))
        found = self.search_results.get(name.strip().casefold())
        return copy.deepcopy(found) if found else None

    async def get_supporters(
        self, album_id: int, band_id: int | None = None
    ) -> list[Supporter]:
        self.calls.append(("get_supporters", album_id))
        return copy.deepcopy(self.supporters.get(album_id, []))

    async def get_fan_collection(self, fan_id: int) -> list[CollectionItem]:
        self.calls.append(("get_fan_collection", fan_id))
        return copy.deepcopy(self.fan_collections.get(fan_id, []))

    async def resolve_streaming_url(self, track_id: int) -> str | None:
        self.calls.append(("resolve_streaming_url", track_id))
        for track in self.tracks.values():
            if track.external_id == track_id:
                return track.streaming_url
        for album in self.albums.values():
            for track in album.tracks:
                if track.external_id == track_id:
                    return track.streaming_url
        return None

    async def wishlist_item(
        self, item_id: int, item_type: str, band_id: int | None = None
    ) -> None:
        self.writes.append(("wishlist_item", (item_id, item_type, band_id)))

    async def follow_band(self, band_id: int) -> None:
        self.writes.append(("follow_band", band_id))

    async def close(self) -> None:
        self.closed = True


@dataclass
class FakeSongkickGateway:
    search_results: dict[str, str] = field(default_factory=dict)
    events: dict[str, list[PerformanceEvent]] = field(default_factory=dict)
    calls: list[tuple[str, object]] = field(default_factory=list)
    closed: bool = False

    async def find_artist_url(self, artist_name: str) -> str | None:
        self.calls.append(("find_artist_url", artist_name))
        return self.search_results.get(artist_name.strip().casefold())

    async def get_events(
        self,
        artist_url: str,
        *,
        locations: list[str] | None = None,
        artist_name: str | None = None,
    ) -> list[PerformanceEvent]:
        self.calls.append(("get_events", artist_url))
        return copy.deepcopy(self.events.get(artist_url, []))

    async def enrich_event(self, event: PerformanceEvent) -> PerformanceEvent:
        return event

    async def close(self) -> None:
        self.closed = True


def demo_album(
    album_id: int,
    title: str,
    artist: ArtistData,
    *,
    tracks: list[tuple[int, str, str | None]] | None = None,
    release_date: datetime | None = None,
    tags: list[str] | None = None,
    tralbum_artist: str | None = None,
    is_preorder: bool = False,
) -> AlbumData:
    release = AlbumData(
        external_id=album_id,
        title=title,
        artist=artist,
        url=f"{artist.url}/album/{title.lower().replace(' ', '-')}",
        artwork_url=f"https://f4.bcbits.com/img/a{album_id}_0.jpg",
        release_date=release_date or datetime(2026, 1, 1, tzinfo=timezone.utc),
        tags=tags or [],
        is_preorder=is_preorder,
        tralbum_artist=tralbum_artist,
    )
    for number, (track_id, track_title, streaming) in enumerate(tracks or [], start=1):
        release.tracks.append(
            TrackData(
                external_id=track_id,
                title=track_title,
                artist=artist,
                album_id=album_id,
                album_title=title,
                url=f"{release.url}#t{number}",
                duration=180.0 + number,
                track_number=number,
                streaming_url=streaming,
                streaming_urls={"mp3-128": streaming} if streaming else {},
                artwork_url=release.artwork_url,
                tags=release.tags,
                tralbum_artist=tralbum_artist,
            )
        )
    return release


def build_demo_gateways() -> tuple[FakeBandcampGateway, FakeSongkickGateway]:
    """A small coherent dataset for `FEEDER_FAKE_UPSTREAM=1`."""
    from .models import utcnow

    alpha = ArtistData(
        external_id=101,
        name="Alpha Waves",
        url="https://alphawaves.bandcamp.com",
        bio="Ambient producer.",
        location="Berlin, Germany",
        external_links={"instagram": "https://instagram.com/alphawaves"},
        songkick_url="https://www.songkick.com/artists/9001-alpha-waves",
        tags=["ambient", "dub"],
    )
    beta = ArtistData(
        external_id=102,
        name="Beta Static",
        url="https://betastatic.bandcamp.com",
        bio="Noise and drones.",
        location="Hamburg, Germany",
        tags=["noise", "drone"],
    )
    gamma = ArtistData(
        external_id=103,
        name="Gamma Field",
        url="https://gammafield.bandcamp.com",
        bio="Followed only.",
        location="London, United Kingdom",
        tags=["ambient"],
    )
    label = ArtistData(
        external_id=104,
        name="Test Label",
        url="https://testlabel.bandcamp.com",
        bio="A label.",
        location="Berlin, Germany",
        is_label=True,
    )

    a1 = demo_album(
        201,
        "Deep Current",
        alpha,
        tracks=[(301, "Undertow", "https://cdn.example/301.mp3")],
        tags=["ambient", "dub"],
    )
    a2 = demo_album(
        202,
        "New Signal",
        alpha,
        tracks=[(302, "Carrier", "https://cdn.example/302.mp3")],
        release_date=utcnow(),
        tags=["ambient", "techno"],
    )
    b1 = demo_album(
        203,
        "Static Bloom",
        beta,
        tracks=[(303, "Hiss", "https://cdn.example/303.mp3")],
        tags=["noise"],
    )
    g1 = demo_album(
        204,
        "Field Notes",
        gamma,
        tracks=[(304, "Meadow", "https://cdn.example/304.mp3")],
        tags=["ambient", "field-recording"],
    )
    l1 = demo_album(
        205,
        "Label Sampler",
        label,
        tracks=[
            (305, "One", "https://cdn.example/305.mp3"),
            (306, "Two", "https://cdn.example/306.mp3"),
        ],
        tags=["ambient", "compilation"],
        tralbum_artist="Alpha Waves",
    )
    compilation = demo_album(
        206,
        "Too Many Artists",
        label,
        tracks=[
            (307, "A", None),
            (308, "B", None),
            (309, "C", None),
            (310, "D", None),
        ],
        tags=["various"],
        tralbum_artist="Various Artists",
    )

    gateway = FakeBandcampGateway(
        artists={a.external_id: a for a in (alpha, beta, gamma, label)},
        albums={
            album.external_id: album
            for album in (a1, a2, b1, g1, l1, compilation)
        },
        collection=[
            CollectionItem(
                item_type="album",
                item_id=201,
                band_id=101,
                tralbum_id=201,
                tralbum_type="a",
                band_name=alpha.name,
                title=a1.title,
                url=a1.url,
            )
        ],
        wishlist=[
            CollectionItem(
                item_type="album",
                item_id=203,
                band_id=102,
                tralbum_id=203,
                tralbum_type="a",
                band_name=beta.name,
                title=b1.title,
                url=b1.url,
            )
        ],
        following=[
            FollowingItem(
                band_id=103, name=gamma.name, url=gamma.url, location=gamma.location
            )
        ],
        feed=[
            FeedItem(
                story_type="new_release",
                item_type="album",
                item_id=202,
                band_id=101,
                band_name=alpha.name,
                title=a2.title,
                url=a2.url,
                release_date=a2.release_date,
            )
        ],
        supporters={
            201: [
                Supporter(fan_id=501, name="Fan One"),
                Supporter(fan_id=502, name="Fan Two"),
            ]
        },
        fan_collections={
            501: [
                CollectionItem(
                    item_type="album",
                    item_id=204,
                    band_id=103,
                    tralbum_id=204,
                    tralbum_type="a",
                    band_name=gamma.name,
                    title=g1.title,
                    url=g1.url,
                )
            ],
            502: [
                CollectionItem(
                    item_type="album",
                    item_id=204,
                    band_id=103,
                    tralbum_id=204,
                    tralbum_type="a",
                    band_name=gamma.name,
                    title=g1.title,
                    url=g1.url,
                )
            ],
        },
        search_results={},
    )
    gateway.tracks = {
        track.external_id: track
        for album in gateway.albums.values()
        for track in album.tracks
    }
    songkick = FakeSongkickGateway(
        search_results={
            beta.name.casefold(): "https://www.songkick.com/artists/9002-beta-static",
            gamma.name.casefold(): "https://www.songkick.com/artists/9003-gamma-field",
        },
        events={
            "https://www.songkick.com/artists/9001-alpha-waves": [
                PerformanceEvent(
                    event_id="80001",
                    title="Alpha Waves live",
                    start_date=datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc),
                    city="Berlin",
                    country="Germany",
                    venue="Kantine",
                    url="https://www.songkick.com/concerts/80001",
                    artist_name=alpha.name,
                ),
                PerformanceEvent(
                    event_id="80002",
                    title="Alpha Waves in Hamburg",
                    start_date=datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc),
                    city="Hamburg",
                    country="Germany",
                    venue="Hafen",
                    url="https://www.songkick.com/concerts/80002",
                    artist_name=alpha.name,
                ),
            ],
            "https://www.songkick.com/artists/9002-beta-static": [
                PerformanceEvent(
                    event_id="80003",
                    title="Beta Static Berlin",
                    start_date=datetime(2027, 1, 9, 20, 0, tzinfo=timezone.utc),
                    city="Berlin",
                    country="Germany",
                    venue="Keller",
                    url="https://www.songkick.com/concerts/80003",
                    artist_name=beta.name,
                )
            ],
        },
    )
    return gateway, songkick
