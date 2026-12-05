"""Upstream ports used by the sync and recommendation engines."""

from __future__ import annotations

from typing import Protocol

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


class BandcampGateway(Protocol):
    async def get_collection(self) -> list[CollectionItem]: ...

    async def get_wishlist(self) -> list[CollectionItem]: ...

    async def get_following(self) -> list[FollowingItem]: ...

    async def get_feed(self, older_than: int | None = None) -> list[FeedItem]: ...

    async def get_album(self, album_id: int, band_id: int | None = None) -> AlbumData: ...

    async def get_track(self, track_id: int, band_id: int | None = None) -> TrackData: ...

    async def get_artist(self, artist_id: int) -> ArtistData: ...

    async def get_artist_releases(self, artist_id: int) -> list[FeedItem]: ...

    async def search_artist(self, name: str) -> ArtistData | None: ...

    async def get_supporters(self, album_id: int, band_id: int | None = None) -> list[Supporter]: ...

    async def get_fan_collection(self, fan_id: int) -> list[CollectionItem]: ...

    async def resolve_streaming_url(self, track_id: int) -> str | None: ...

    async def wishlist_item(
        self, item_id: int, item_type: str, band_id: int | None = None
    ) -> None: ...

    async def follow_band(self, band_id: int) -> None: ...

    async def close(self) -> None: ...


class SongkickGateway(Protocol):
    async def find_artist_url(self, artist_name: str) -> str | None: ...

    async def get_events(
        self,
        artist_url: str,
        *,
        locations: list[str] | None = None,
        artist_name: str | None = None,
    ) -> list[PerformanceEvent]: ...

    async def enrich_event(self, event: PerformanceEvent) -> PerformanceEvent: ...

    async def close(self) -> None: ...
