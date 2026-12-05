"""Normalized upstream domain objects and stable identifiers."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Literal


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | date | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return value.isoformat()


def parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    for parser in (datetime.fromisoformat,):
        try:
            parsed = parser(text)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    for fmt in ("%d %b %Y %H:%M:%S %Z", "%d %b %Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def entity_id(kind: Literal["artist", "album", "track"], external_id: int | str) -> str:
    return f"bc_{kind}_{external_id}"


def parse_entity_id(value: str) -> tuple[str | None, str | None]:
    parts = value.split("_", 2)
    if len(parts) != 3 or parts[0] != "bc":
        return None, None
    return parts[1], parts[2]


@dataclass(slots=True)
class ArtistData:
    external_id: int
    name: str
    url: str | None = None
    bio: str | None = None
    location: str | None = None
    external_links: dict[str, str] = field(default_factory=dict)
    songkick_url: str | None = None
    image_url: str | None = None
    tags: list[str] = field(default_factory=list)
    subdomain: str | None = None
    is_label: bool = False

    @property
    def id(self) -> str:
        return entity_id("artist", self.external_id)

    def monitored(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "bio": self.bio or "",
            "location": self.location or "",
            "external_links": dict(sorted(self.external_links.items())),
            "songkick_url": self.songkick_url or "",
        }

    def content_hash(self) -> str:
        return sha256_of(self.monitored())

    def to_metadata(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "artist",
            "external_id": str(self.external_id),
            "name": self.name,
            "url": self.url,
            "bio": self.bio,
            "location": self.location,
            "external_links": dict(sorted(self.external_links.items())),
            "songkick_url": self.songkick_url,
            "image_url": self.image_url,
            "tags": list(self.tags),
            "subdomain": self.subdomain,
            "is_label": self.is_label,
        }


@dataclass(slots=True)
class TrackData:
    external_id: int
    title: str
    artist: ArtistData | None = None
    album_id: int | None = None
    album_title: str | None = None
    url: str | None = None
    duration: float | None = None
    track_number: int = 0
    streaming_url: str | None = None
    streaming_urls: dict[str, str] = field(default_factory=dict)
    artwork_url: str | None = None
    tags: list[str] = field(default_factory=list)
    tralbum_artist: str | None = None

    @property
    def id(self) -> str:
        return entity_id("track", self.external_id)

    def to_metadata(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "track",
            "external_id": str(self.external_id),
            "title": self.title,
            "artist": self.artist.to_metadata() if self.artist else None,
            "artist_id": self.artist.id if self.artist else None,
            "album_id": entity_id("album", self.album_id) if self.album_id else None,
            "album_external_id": str(self.album_id) if self.album_id else None,
            "album_title": self.album_title,
            "url": self.url,
            "duration": self.duration,
            "track_number": self.track_number,
            "streaming_url": self.streaming_url,
            "streaming_urls": dict(self.streaming_urls),
            "artwork_url": self.artwork_url,
            "tags": list(self.tags),
            "tralbum_artist": self.tralbum_artist,
        }


@dataclass(slots=True)
class AlbumData:
    external_id: int
    title: str
    artist: ArtistData
    url: str | None = None
    artwork_url: str | None = None
    release_date: datetime | None = None
    tags: list[str] = field(default_factory=list)
    about: str | None = None
    is_preorder: bool = False
    tralbum_artist: str | None = None
    tracks: list[TrackData] = field(default_factory=list)
    supporters: list[int] = field(default_factory=list)
    release_type: Literal["album", "track"] = "album"

    @property
    def id(self) -> str:
        return entity_id("album", self.external_id)

    def performers(self) -> list[str]:
        values = {self.tralbum_artist or ""}
        values.update(track.tralbum_artist or "" for track in self.tracks)
        return [value.strip() for value in values if value and value.strip()]

    def is_compilation(self) -> bool:
        performers = self.performers()
        if any(value.casefold() == "various artists" for value in performers):
            return True
        return len({value.casefold() for value in performers}) > 3

    def to_metadata(self, *, performer_ids: list[str] | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "album",
            "release_type": self.release_type,
            "external_id": str(self.external_id),
            "title": self.title,
            "artist": self.artist.to_metadata(),
            "artist_id": self.artist.id,
            "performers": list(performer_ids or [self.artist.id]),
            "tralbum_artist": self.tralbum_artist,
            "url": self.url,
            "artwork_url": self.artwork_url,
            "release_date": iso(self.release_date),
            "tags": list(self.tags),
            "about": self.about,
            "is_preorder": self.is_preorder,
            "is_compilation": self.is_compilation(),
            "tracks": [track.to_metadata() for track in self.tracks],
            "supporters": list(self.supporters),
        }


@dataclass(slots=True)
class CollectionItem:
    item_type: str
    item_id: int
    band_id: int
    tralbum_id: int | None = None
    tralbum_type: str | None = None
    band_name: str = ""
    title: str = ""
    url: str | None = None
    art_url: str | None = None
    is_preorder: bool = False
    token: str | None = None

    @property
    def kind(self) -> Literal["album", "track"]:
        return "track" if self.tralbum_type == "t" else "album"

    @property
    def release_id(self) -> int:
        return self.tralbum_id or self.item_id

    @property
    def entity_id(self) -> str:
        return entity_id(self.kind, self.release_id)


@dataclass(slots=True)
class FollowingItem:
    band_id: int
    name: str = ""
    url: str | None = None
    location: str | None = None
    token: str | None = None

    @property
    def entity_id(self) -> str:
        return entity_id("artist", self.band_id)


@dataclass(slots=True)
class FeedItem:
    story_type: str
    item_type: Literal["album", "track"]
    item_id: int
    band_id: int
    band_name: str = ""
    title: str = ""
    url: str | None = None
    art_url: str | None = None
    release_date: datetime | None = None
    track_id: int | None = None
    track_title: str | None = None
    streaming_url: str | None = None

    @property
    def entity_id(self) -> str:
        return entity_id(self.item_type, self.item_id)


@dataclass(slots=True)
class Supporter:
    fan_id: int
    name: str = ""
    url: str | None = None


@dataclass(slots=True)
class PerformanceEvent:
    event_id: str
    title: str
    start_date: datetime | None = None
    city: str | None = None
    country: str | None = None
    venue: str | None = None
    url: str | None = None
    artist_name: str | None = None
    price: str | None = None
    price_amount: float | None = None
    price_currency: str | None = None
    ticket_url: str | None = None
    ticket_vendor: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
