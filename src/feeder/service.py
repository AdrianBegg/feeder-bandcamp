"""Collector, delta engine, rules engine, and recommendation engine."""

from __future__ import annotations

import asyncio
import logging
import math
import random
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Iterable

from .db import Database
from .gateway import BandcampGateway, SongkickGateway
from .identity import resolve_album_artists
from .models import (
    AlbumData,
    ArtistData,
    CollectionItem,
    FeedItem,
    FollowingItem,
    PerformanceEvent,
    TrackData,
    entity_id as make_entity_id,
    iso,
    parse_datetime,
    sha256_of,
    utcnow,
)

logger = logging.getLogger(__name__)


def _artist_payload(artist: ArtistData, *, source: str = "seed_artists") -> dict[str, Any]:
    return {
        "id": artist.id,
        "source": source,
        "name": artist.name,
        "url": artist.url,
        "bio": artist.bio,
        "location": artist.location,
        "external_links": dict(sorted(artist.external_links.items())),
        "songkick_url": artist.songkick_url,
        "image_url": artist.image_url,
    }


def _track_payload(track: TrackData) -> dict[str, Any]:
    return {
        "id": track.id,
        "external_id": str(track.external_id),
        "title": track.title,
        "duration": track.duration,
        "track_number": track.track_number,
        "streaming_url": track.streaming_url,
        "artwork_url": track.artwork_url,
        "url": track.url,
    }


def _release_payload(
    release: AlbumData | TrackData,
    *,
    artist_name: str,
    release_type: str,
    newly_streamable: list[TrackData] | None = None,
    source: str = "discography",
) -> dict[str, Any]:
    if isinstance(release, AlbumData):
        tracks = release.tracks
        title = release.title
        artwork = release.artwork_url
        url = release.url
        release_date = release.release_date
        entity_id = release.id
    else:
        tracks = [release]
        title = release.title
        artwork = release.artwork_url
        url = release.url
        release_date = None
        entity_id = release.id
    streamable = newly_streamable if newly_streamable is not None else tracks
    return {
        "id": entity_id,
        "source": source,
        "release_type": release_type,
        "title": title,
        "artist": artist_name,
        "artist_id": release.artist.id if release.artist else None,
        "artwork_url": artwork,
        "purchase_url": url,
        "release_date": iso(release_date),
        "tracks": [_track_payload(track) for track in tracks],
        "newly_streamable_tracks": [
            _track_payload(track) for track in streamable if track.streaming_url
        ],
        "newly_streamable_track_ids": [
            track.id for track in streamable if track.streaming_url
        ],
    }


def _performance_payload(
    artist: ArtistData, event: PerformanceEvent, matched: dict[str, str]
) -> dict[str, Any]:
    return {
        "songkick_event_id": event.event_id,
        "source": "songkick",
        "title": event.title,
        "artist": artist.name,
        "artist_id": artist.id,
        "start_date": iso(event.start_date),
        "venue": event.venue,
        "city": event.city,
        "country": event.country,
        "url": event.url,
        "price": event.price,
        "price_amount": event.price_amount,
        "price_currency": event.price_currency,
        "ticket_url": event.ticket_url,
        "ticket_vendor": event.ticket_vendor,
        "matched_location": matched,
    }


def _cosine(left: dict[str, float], right: dict[str, float]) -> float:
    if not left or not right:
        return 0.0
    dot = sum(value * right.get(tag, 0.0) for tag, value in left.items())
    left_norm = math.sqrt(sum(value * value for value in left.values()))
    right_norm = math.sqrt(sum(value * value for value in right.values()))
    if not left_norm or not right_norm:
        return 0.0
    return dot / (left_norm * right_norm)


class FeederService:
    def __init__(
        self,
        db: Database,
        config: Any,
        bandcamp: BandcampGateway,
        songkick: SongkickGateway,
        *,
        clock=utcnow,
        rng: random.Random | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.bandcamp = bandcamp
        self.songkick = songkick
        self.clock = clock
        self.rng = rng or random.Random()
        self.sync_progress: dict[str, Any] | None = None
        self._artist_cache: dict[str, ArtistData] = {}
        self._artist_ids: set[str] = set()

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------
    def _progress(self, job: str, phase: str, **fields: Any) -> None:
        """Expose a coarse, low-overhead view of the current sync."""
        now = self.clock().isoformat()
        if self.sync_progress is None or self.sync_progress.get("job") != job:
            self.sync_progress = {"job": job, "started_at": now}
        self.sync_progress.update({"phase": phase, "updated_at": now, **fields})

    def mark_sync_error(self, job: str, error: Exception) -> None:
        if self.sync_progress is None or self.sync_progress.get("job") != job:
            self.sync_progress = {"job": job, "started_at": self.clock().isoformat()}
        self.sync_progress.update(
            {
                "phase": "error",
                "error": str(error),
                "updated_at": self.clock().isoformat(),
            }
        )

    def _artist_from_row(self, row: dict[str, Any]) -> ArtistData:
        metadata = row.get("metadata") or {}
        return ArtistData(
            external_id=int(row["external_id"]),
            name=str(metadata.get("name") or ""),
            url=metadata.get("url"),
            bio=metadata.get("bio"),
            location=metadata.get("location"),
            external_links=dict(metadata.get("external_links") or {}),
            songkick_url=row.get("songkick_url"),
            image_url=metadata.get("image_url"),
            tags=list(metadata.get("tags") or []),
            subdomain=metadata.get("subdomain"),
            is_label=bool(metadata.get("is_label")),
        )

    def _prime_artist_cache(self) -> None:
        if self._artist_cache:
            return
        for row in self.db.list_entities("artist"):
            name = str((row.get("metadata") or {}).get("name") or "").strip()
            self._artist_ids.add(row["id"])
            if name:
                self._artist_cache.setdefault(name.casefold(), self._artist_from_row(row))

    async def search_artist(self, name: str) -> ArtistData | None:
        """Resolve an explicit performer name at most once per process."""
        key = name.strip().casefold()
        if not key:
            return None
        if key in self._artist_cache:
            return self._artist_cache[key]
        found = await self.bandcamp.search_artist(name.strip())
        if found is not None and found.name:
            self._remember_artist(found)
        return found

    def _remember_artist(self, artist: ArtistData) -> None:
        name = (artist.name or "").strip()
        if name:
            self._artist_cache[name.casefold()] = artist
        if not artist.external_id or artist.id in self._artist_ids:
            return
        self.db.upsert_entity(
            entity_id=artist.id,
            kind="artist",
            external_id=artist.external_id,
            metadata=artist.to_metadata(),
            content_hash=artist.content_hash(),
            songkick_url=artist.songkick_url,
            songkick_checked_at=self.clock() if artist.songkick_url else None,
            now=self.clock(),
        )
        self._artist_ids.add(artist.id)

    def _last_cursor_at(self, source_key: str) -> datetime | None:
        for row in self.db.list_cursors():
            if row.get("source_key") == source_key:
                return parse_datetime(row.get("last_run_at"))
        return None

    def _first_seen(self, entity_id: str) -> datetime | None:
        entity = self.db.get_entity(entity_id)
        return parse_datetime(entity.get("first_seen_at")) if entity else None

    async def _artist_for_id(self, artist_id: int, fallback_name: str = "") -> ArtistData:
        artist = await self.bandcamp.get_artist(artist_id)
        if not artist.name:
            artist.name = fallback_name
        return artist

    async def _resolve_track_artist(
        self,
        track: TrackData,
        known_artists: dict[str, ArtistData] | None = None,
    ) -> ArtistData | None:
        owner = track.artist
        if owner is None:
            return None
        credit = (track.tralbum_artist or "").strip()
        if not credit:
            return owner
        key = credit.casefold()
        if known_artists and key in known_artists:
            return known_artists[key]
        if key == owner.name.strip().casefold():
            return owner
        found = await self.search_artist(credit)
        return found or owner

    def _display_artist(self, album: AlbumData, artists: list[ArtistData]) -> str:
        credit = (album.tralbum_artist or "").strip()
        owner = album.artist
        if credit and credit.casefold() != owner.name.strip().casefold():
            return credit
        if artists and artists[0].name:
            return artists[0].name
        return owner.name

    async def _store_album(
        self, album: AlbumData
    ) -> tuple[dict[str, Any], list[ArtistData], dict[str, Any] | None]:
        resolution = await resolve_album_artists(album, self)
        for artist in resolution.artists:
            self._remember_artist(artist)
        metadata = album.to_metadata(performer_ids=resolution.ids)
        metadata["performer_names"] = [artist.name for artist in resolution.artists]
        metadata["display_artist"] = self._display_artist(album, resolution.artists)
        existing = self.db.get_entity(album.id)
        now = self.clock()
        self.db.upsert_entity(
            entity_id=album.id,
            kind="album",
            external_id=album.external_id,
            metadata=metadata,
            content_hash=sha256_of(metadata),
            now=now,
        )
        known_artists = {
            artist.name.strip().casefold(): artist
            for artist in resolution.artists
            if artist.name.strip()
        }
        for track in album.tracks:
            await self._store_track(
                track, album=album, now=now, known_artists=known_artists
            )
        return metadata, resolution.artists, existing

    async def _store_track(
        self,
        track: TrackData,
        *,
        album: AlbumData | None = None,
        now: datetime | None = None,
        known_artists: dict[str, ArtistData] | None = None,
    ) -> tuple[dict[str, Any], ArtistData | None, dict[str, Any] | None]:
        artist = await self._resolve_track_artist(track, known_artists)
        if artist is not None:
            track.artist = artist
            self._remember_artist(artist)
        if album is not None:
            track.album_id = album.external_id
            track.album_title = album.title
            track.artwork_url = track.artwork_url or album.artwork_url
        metadata = track.to_metadata()
        if artist is not None:
            metadata["performers"] = [artist.id]
            metadata["display_artist"] = artist.name
        existing = self.db.get_entity(track.id)
        self.db.upsert_entity(
            entity_id=track.id,
            kind="track",
            external_id=track.external_id,
            metadata=metadata,
            content_hash=sha256_of(metadata),
            now=now or self.clock(),
        )
        return metadata, artist, existing

    # ------------------------------------------------------------------
    # Library sync
    # ------------------------------------------------------------------
    async def sync_library(self) -> dict[str, Any]:
        """Full collection, wishlist, and following sync."""
        self._prime_artist_cache()
        last_library_sync = self._last_cursor_at("bc_collection")
        refresh_profiles = (
            last_library_sync is None
            or self.clock() - last_library_sync >= timedelta(hours=12)
        )
        logger.info("library sync: fetching collection")
        self._progress("library", "collection")
        collection = await self.bandcamp.get_collection()
        self._progress("library", "wishlist", collection=len(collection))
        wishlist = await self.bandcamp.get_wishlist()
        self._progress("library", "following", wishlist=len(wishlist))
        following = await self.bandcamp.get_following()
        logger.info(
            "library sync: collection=%d wishlist=%d following=%d",
            len(collection),
            len(wishlist),
            len(following),
        )

        release_cache: dict[tuple[str, int], AlbumData | TrackData] = {}
        seen_collected: set[str] = set()
        seen_wishlisted: set[str] = set()
        seen_following: set[str] = set()

        failures = 0
        release_total = len(collection) + len(wishlist)
        release_done = 0
        self._progress(
            "library", "releases", releases_total=release_total, releases_done=0
        )
        for item, state, seen in (
            *((item, "collected", seen_collected) for item in collection),
            *((item, "wishlisted", seen_wishlisted) for item in wishlist),
        ):
            existing = self.db.get_entity(item.entity_id)
            if existing is not None:
                # The release details are already stored; only the library
                # state can have changed. Re-fetching every owned release on
                # every sync is the main source of needless API traffic.
                seen.add(item.entity_id)
                preorder = bool(
                    existing["metadata"].get("is_preorder") or item.is_preorder
                )
                self.db.set_library_state(
                    item.entity_id,
                    state,
                    is_preorder=preorder,
                    synced_at=self.clock(),
                )
                release_done += 1
                self._progress(
                    "library",
                    "releases",
                    releases_total=release_total,
                    releases_done=release_done,
                )
                continue
            try:
                release = await self._fetch_release(item, release_cache)
            except Exception as error:
                failures += 1
                logger.warning("could not fetch release %s: %r", item.entity_id, error)
                # A challenge, rate limit, or expired token fails every item.
                # Stop after a few so logs stay readable and we stop hammering
                # Bandcamp; a success resets the budget for isolated bad items.
                if failures >= 3:
                    raise
                continue
            failures = 0
            release_done += 1
            self._progress(
                "library",
                "releases",
                releases_total=release_total,
                releases_done=release_done,
            )
            logger.info(
                "library: [%d/%d] fetched %s %s",
                release_done,
                release_total,
                item.kind,
                item.title or item.entity_id,
            )
            if isinstance(release, AlbumData):
                await self._store_album(release)
                preorder = bool(release.is_preorder or item.is_preorder)
            else:
                await self._store_track(release)
                preorder = bool(item.is_preorder)
            seen.add(item.entity_id)
            self.db.set_library_state(
                item.entity_id,
                state,
                is_preorder=preorder,
                synced_at=self.clock(),
            )

        for item in following:
            seen_following.add(item.entity_id)
            existing = self.db.get_library_item(item.entity_id)
            if existing and existing["state"] == "blocked":
                continue
            # Ensure the artist row exists before the foreign-keyed state row.
            if self.db.get_entity(item.entity_id) is None:
                self.db.upsert_entity(
                    entity_id=item.entity_id,
                    kind="artist",
                    external_id=item.band_id,
                    metadata={
                        "id": item.entity_id,
                        "type": "artist",
                        "external_id": str(item.band_id),
                        "name": item.name,
                        "url": item.url,
                        "location": item.location,
                        "bio": None,
                        "external_links": {},
                        "songkick_url": None,
                        "tags": [],
                    },
                    content_hash=sha256_of({"name": item.name}),
                    now=self.clock(),
                )
            self.db.set_library_state(
                item.entity_id, "following", is_preorder=False, synced_at=self.clock()
            )

        self._remove_stale(
            {
                "collected": seen_collected,
                "wishlisted": seen_wishlisted,
                "following": seen_following,
            }
        )
        self.db.set_cursor("bc_collection", None, run_at=self.clock())
        self.db.set_cursor("bc_wishlist", None, run_at=self.clock())
        self.db.set_cursor("bc_following", None, run_at=self.clock())

        artists = await self._sync_seed_artists(refresh_profiles=refresh_profiles)
        releases = await self._sync_artist_releases()
        self._progress(
            "library",
            "complete",
            collection=len(collection),
            wishlist=len(wishlist),
            following=len(following),
            seed_artists=len(artists),
            releases_checked=releases,
        )
        logger.info(
            "library sync complete: %d artists, %d releases checked",
            len(artists),
            releases,
        )
        return {
            "collection": len(collection),
            "wishlist": len(wishlist),
            "following": len(following),
            "seed_artists": len(artists),
            "releases_checked": releases,
        }

    async def _fetch_release(
        self,
        item: CollectionItem,
        cache: dict[tuple[str, int], AlbumData | TrackData] | None = None,
    ) -> AlbumData | TrackData:
        key = (item.kind, item.release_id)
        if cache is not None and key in cache:
            return cache[key]
        if item.kind == "track":
            release: AlbumData | TrackData = await self.bandcamp.get_track(
                item.release_id, item.band_id
            )
        else:
            release = await self.bandcamp.get_album(item.release_id, item.band_id)
        if cache is not None:
            cache[key] = release
        return release

    def _remove_stale(self, seen: dict[str, set[str]]) -> None:
        for state, ids in seen.items():
            for row in self.db.list_library({state}):
                if row["entity_id"] not in ids:
                    self.db.delete_library_item(row["entity_id"])

    # ------------------------------------------------------------------
    # Artist directory
    # ------------------------------------------------------------------
    async def _sync_seed_artists(
        self, *, refresh_profiles: bool = True
    ) -> list[ArtistData]:
        seeds = self.db.seed_artist_ids()
        artists: list[ArtistData] = []
        failures = 0
        self._progress(
            "library", "seed_artists", artists_total=len(seeds), artists_done=0
        )
        logger.info("seed artists: refreshing %d artists", len(seeds))
        for entity_id in sorted(seeds):
            entity = self.db.get_entity(entity_id)
            external_id = entity["external_id"] if entity else entity_id.rsplit("_", 1)[-1]
            if not refresh_profiles and entity:
                artist = self._artist_from_row(entity)
                if artist.name:
                    artists.append(artist)
                    self._progress(
                        "library",
                        "seed_artists",
                        artists_total=len(seeds),
                        artists_done=len(artists),
                    )
                    logger.info(
                        "seed artists: [%d/%d] %s (cached)",
                        len(artists),
                        len(seeds),
                        artist.name,
                    )
                    continue
            try:
                artist = await self._artist_for_id(int(external_id))
            except Exception as error:
                failures += 1
                logger.warning("could not refresh artist %s: %r", entity_id, error)
                if failures >= 3:
                    raise
                continue
            failures = 0
            if not artist.external_id:
                artist.external_id = int(external_id)
            if entity:
                # Preserve the cached resolution when a profile refresh does not
                # repeat it, so the monitored hash stays stable.
                artist.songkick_url = artist.songkick_url or entity.get("songkick_url")
                if not artist.external_links:
                    artist.external_links = dict(
                        entity["metadata"].get("external_links") or {}
                    )
            artists.append(artist)
            self._progress(
                "library",
                "seed_artists",
                artists_total=len(seeds),
                artists_done=len(artists),
            )
            logger.info(
                "seed artists: [%d/%d] %s",
                len(artists),
                len(seeds),
                artist.name or entity_id,
            )
            old_hash = entity.get("content_hash") if entity else None
            old_monitored = (
                {
                    "name": entity["metadata"].get("name", ""),
                    "bio": entity["metadata"].get("bio") or "",
                    "location": entity["metadata"].get("location") or "",
                    "external_links": entity["metadata"].get("external_links") or {},
                    "songkick_url": entity["metadata"].get("songkick_url") or "",
                }
                if entity
                else None
            )
            now = self.clock()
            self.db.upsert_entity(
                entity_id=artist.id,
                kind="artist",
                external_id=artist.external_id,
                metadata=artist.to_metadata(),
                content_hash=artist.content_hash(),
                songkick_url=artist.songkick_url,
                songkick_checked_at=now if artist.songkick_url else None,
                now=now,
            )
            library_state = self.db.get_library_item(artist.id)
            source = library_state["state"] if library_state else "seed_artists"
            added = not self.db.event_exists(
                feed_name="artist.updated", entity_id=artist.id, event_type="artist_added"
            )
            if added:
                self.db.append_event(
                    feed_name="artist.updated",
                    event_type="artist_added",
                    entity_id=artist.id,
                    payload=_artist_payload(artist, source=source),
                    created_at=now,
                )
            elif old_monitored is not None and old_hash != artist.content_hash():
                self.db.append_event(
                    feed_name="artist.updated",
                    event_type="artist_profile_changed",
                    entity_id=artist.id,
                    payload=_artist_payload(artist, source=source),
                    created_at=now,
                )
        return artists

    async def _sync_artist_releases(self) -> int:
        seeds = self.db.seed_artist_ids()
        checked = 0
        failures = 0
        artists_done = 0
        self._progress(
            "library",
            "discography",
            artists_total=len(seeds),
            artists_done=0,
            releases_done=0,
        )
        logger.info("discography: scanning %d artists", len(seeds))
        for entity_id in sorted(seeds):
            entity = self.db.get_entity(entity_id)
            if not entity:
                continue
            first_seen = parse_datetime(entity.get("first_seen_at"))
            external_id = int(entity["external_id"])
            try:
                releases = await self.bandcamp.get_artist_releases(external_id)
            except Exception as error:
                failures += 1
                logger.warning("could not list releases for %s: %r", entity_id, error)
                if failures >= 3:
                    raise
                continue
            failures = 0
            artist_name = (entity.get("metadata") or {}).get("name") or entity_id
            logger.info(
                "discography: [%d/%d] %s (%d releases)",
                artists_done + 1,
                len(seeds),
                artist_name,
                len(releases),
            )
            for item in releases:
                checked += 1
                self._progress(
                    "library",
                    "discography",
                    artists_total=len(seeds),
                    artists_done=artists_done,
                    releases_done=checked,
                )
                release_entity_id = make_entity_id(
                    "album" if item.item_type == "album" else "track", item.item_id
                )
                if self.db.get_entity(release_entity_id) is not None:
                    # Already indexed by the collection/wishlist pass or a
                    # previous discography scan. New releases and pre-order
                    # unlocks have dedicated passes.
                    failures = 0
                    continue
                logger.info(
                    "discography: new %s %s by %s",
                    item.item_type,
                    item.title or item.item_id,
                    artist_name,
                )
                try:
                    if item.item_type == "album":
                        album = await self.bandcamp.get_album(item.item_id, external_id)
                        await self._process_album_release(
                            album, source="discography", first_seen=first_seen
                        )
                    else:
                        track = await self.bandcamp.get_track(item.item_id, external_id)
                        await self._process_track_release(
                            track,
                            source="discography",
                            first_seen=first_seen,
                            release_date=item.release_date,
                        )
                except Exception as error:
                    failures += 1
                    logger.warning("could not process release %s: %r", item.item_id, error)
                    if failures >= 3:
                        raise
                else:
                    failures = 0
            artists_done += 1
            self._progress(
                "library",
                "discography",
                artists_total=len(seeds),
                artists_done=artists_done,
                releases_done=checked,
            )
        return checked

    async def _process_album_release(
        self,
        album: AlbumData,
        *,
        source: str,
        first_seen: datetime | None,
    ) -> None:
        metadata, artists, existed = await self._store_album(album)
        if self.db.event_exists(feed_name="music.released", entity_id=album.id):
            return
        release_date = album.release_date
        should_emit = bool(
            release_date and first_seen and release_date > first_seen
        )
        if source == "fan_feed":
            # The fan feed is Bandcamp's real-time new-release stream; a story
            # that reaches us is new even if its release date is timezone-close
            # to the artist's first index.
            should_emit = True
        if not should_emit:
            return
        payload = _release_payload(
            album,
            artist_name=metadata.get("display_artist") or album.artist.name,
            release_type="album",
            source=source,
        )
        self.db.append_event(
            feed_name="music.released",
            event_type="album_published",
            entity_id=album.id,
            payload=payload,
            created_at=self.clock(),
        )

    async def _process_track_release(
        self,
        track: TrackData,
        *,
        source: str,
        first_seen: datetime | None,
        release_date: datetime | None = None,
    ) -> None:
        metadata, artist, existed = await self._store_track(track)
        if self.db.event_exists(feed_name="music.released", entity_id=track.id):
            return
        should_emit = bool(
            release_date and first_seen and release_date > first_seen
        )
        if source == "fan_feed":
            should_emit = True
        if not should_emit:
            return
        payload = _release_payload(
            track,
            artist_name=metadata.get("display_artist")
            or (artist.name if artist else "")
            or (track.artist.name if track.artist else ""),
            release_type="track",
            source=source,
        )
        self.db.append_event(
            feed_name="music.released",
            event_type="track_published",
            entity_id=track.id,
            payload=payload,
            created_at=self.clock(),
        )

    # ------------------------------------------------------------------
    # Fan feed and pre-orders
    # ------------------------------------------------------------------
    async def sync_fan_feed(self) -> dict[str, Any]:
        items = await self.bandcamp.get_feed()
        seeds = self.db.seed_artist_ids()
        processed = 0
        self._progress("fan_feed", "stories", stories_total=len(items), stories_done=0)
        for item in items:
            artist_id = f"bc_artist_{item.band_id}"
            if artist_id not in seeds:
                continue
            entity = self.db.get_entity(artist_id)
            first_seen = parse_datetime(entity.get("first_seen_at")) if entity else None
            try:
                if item.item_type == "album":
                    album = await self.bandcamp.get_album(item.item_id, item.band_id)
                    await self._process_album_release(
                        album, source="fan_feed", first_seen=first_seen
                    )
                else:
                    track = await self.bandcamp.get_track(item.item_id, item.band_id)
                    await self._process_track_release(
                        track,
                        source="fan_feed",
                        first_seen=first_seen,
                        release_date=item.release_date,
                    )
                processed += 1
                self._progress(
                    "fan_feed",
                    "stories",
                    stories_total=len(items),
                    stories_done=processed,
                )
            except Exception as error:
                logger.warning("could not process feed item %s: %r", item.item_id, error)
        self.db.set_cursor("bc_fan_feed", None, run_at=self.clock())
        self._progress("fan_feed", "complete", stories=len(items), processed=processed)
        return {"stories": len(items), "processed": processed}

    async def sync_preorders(self) -> dict[str, Any]:
        rows = self.db.list_preorders()
        checked = 0
        unlocked = 0
        self._progress("preorders", "checking", preorders_total=len(rows), checked=0)
        for row in rows:
            entity = self.db.get_entity(row["entity_id"])
            if not entity:
                continue
            checked += 1
            self._progress(
                "preorders",
                "checking",
                preorders_total=len(rows),
                checked=checked,
                unlocked=unlocked,
            )
            metadata = entity["metadata"]
            if entity["type"] == "album":
                try:
                    album = await self.bandcamp.get_album(
                        int(entity["external_id"]), metadata.get("artist", {}).get("external_id")
                    )
                except Exception as error:
                    logger.warning("preorder album %s failed: %r", entity["id"], error)
                    continue
                old_urls = {
                    str(track.get("external_id")): track.get("streaming_url")
                    for track in metadata.get("tracks", [])
                }
                newly = [
                    track
                    for track in album.tracks
                    if track.streaming_url
                    and not old_urls.get(str(track.external_id))
                ]
                await self._store_album(album)
                if not album.is_preorder:
                    self.db.set_library_state(
                        album.id,
                        row["state"],
                        is_preorder=False,
                        synced_at=self.clock(),
                    )
                if newly and not self.db.event_exists(
                    feed_name="music.preorder_updated", entity_id=album.id
                ):
                    payload = _release_payload(
                        album,
                        artist_name=metadata.get("display_artist")
                        or album.artist.name,
                        release_type="album",
                        newly_streamable=newly,
                        source="preorders",
                    )
                    self.db.append_event(
                        feed_name="music.preorder_updated",
                        event_type="preorder_unlocked",
                        entity_id=album.id,
                        payload=payload,
                        created_at=self.clock(),
                    )
                    unlocked += 1
            else:
                artist_meta = metadata.get("artist") or {}
                band_id = (
                    int(artist_meta["external_id"])
                    if artist_meta.get("external_id")
                    else None
                )
                try:
                    track = await self.bandcamp.get_track(
                        int(entity["external_id"]), band_id
                    )
                except Exception as error:
                    logger.warning("preorder track %s failed: %r", entity["id"], error)
                    continue
                old_url = metadata.get("streaming_url")
                await self._store_track(track)
                if track.streaming_url and not old_url and not self.db.event_exists(
                    feed_name="music.preorder_updated", entity_id=track.id
                ):
                    payload = _release_payload(
                        track,
                        artist_name=metadata.get("display_artist")
                        or (track.artist.name if track.artist else ""),
                        release_type="track",
                        newly_streamable=[track],
                        source="preorders",
                    )
                    self.db.append_event(
                        feed_name="music.preorder_updated",
                        event_type="preorder_unlocked",
                        entity_id=track.id,
                        payload=payload,
                        created_at=self.clock(),
                    )
                    unlocked += 1
        self.db.set_cursor("bc_preorders", None, run_at=self.clock())
        self._progress("preorders", "complete", checked=checked, unlocked=unlocked)
        return {"checked": checked, "unlocked": unlocked}

    # ------------------------------------------------------------------
    # Performances
    # ------------------------------------------------------------------
    def _match_location(self, event: PerformanceEvent) -> dict[str, str] | None:
        local = [
            loc
            for loc in self.config.target_locations
            if loc.tier == "local_city"
        ]
        national = [
            loc
            for loc in self.config.target_locations
            if loc.tier == "national"
        ]
        city = (event.city or "").strip().casefold()
        country = (event.country or "").strip().casefold()
        if city:
            for loc in local:
                if (loc.city or "").strip().casefold() == city:
                    return {"tier": "local_city", "value": loc.city or ""}
        if country:
            for loc in national:
                if (loc.country or "").strip().casefold() == country:
                    return {"tier": "national", "value": loc.country or ""}
        return None

    async def sync_performances(self) -> dict[str, Any]:
        artists = await self._sync_seed_artists(refresh_profiles=False)
        cache_window = timedelta(days=14)
        emitted = 0
        checked = 0
        locations = list(
            dict.fromkeys(
                [
                    location.city
                    for location in self.config.target_locations
                    if location.tier == "local_city" and location.city
                ]
                + [
                    location.country
                    for location in self.config.target_locations
                    if location.tier == "national" and location.country
                ]
            )
        )
        self._progress(
            "songkick", "events", artists_total=len(artists), artists_done=0, emitted=0
        )
        for artist in artists:
            entity = self.db.get_entity(artist.id)
            if not entity:
                continue
            checked += 1
            self._progress(
                "songkick",
                "events",
                artists_total=len(artists),
                artists_done=checked,
                emitted=emitted,
            )
            checked_at = parse_datetime(entity.get("songkick_checked_at"))
            stored_url = entity.get("songkick_url")
            negative_cache = stored_url == "not_found"
            songkick_url = None if negative_cache else stored_url
            cached = (
                checked_at is not None
                and self.clock() - checked_at < cache_window
                and (songkick_url is not None or negative_cache)
            )
            if not cached:
                artist_url = (
                    None if artist.songkick_url == "not_found" else artist.songkick_url
                )
                songkick_url = artist_url or (
                    None if negative_cache else stored_url
                )
                if not songkick_url:
                    songkick_url = await self.songkick.find_artist_url(artist.name)
                stored = songkick_url or "not_found"
                self.db.set_songkick_resolution(
                    artist.id, stored, checked_at=self.clock()
                )
                if stored != stored_url:
                    metadata = dict(entity["metadata"])
                    metadata["songkick_url"] = songkick_url
                    self.db.upsert_entity(
                        entity_id=artist.id,
                        kind="artist",
                        external_id=entity["external_id"],
                        metadata=metadata,
                        content_hash=sha256_of(metadata),
                        songkick_url=stored,
                        songkick_checked_at=self.clock(),
                        now=self.clock(),
                    )
            if not songkick_url:
                continue
            try:
                events = await self.songkick.get_events(
                    songkick_url,
                    locations=locations,
                    artist_name=artist.name,
                )
            except Exception as error:
                logger.warning("Songkick fetch failed for %s: %r", artist.name, error)
                continue
            for event in events:
                matched = self._match_location(event)
                if matched is None:
                    continue
                existing_ticket = self.db.get_performance_ticket(event.event_id)
                if not existing_ticket or (
                    not existing_ticket.get("ticket_url")
                    and not existing_ticket.get("price")
                ):
                    try:
                        event = await self.songkick.enrich_event(event)
                        self.db.upsert_performance_ticket(
                            event.event_id,
                            price=event.price,
                            price_amount=event.price_amount,
                            price_currency=event.price_currency,
                            ticket_url=event.ticket_url,
                            ticket_vendor=event.ticket_vendor,
                        )
                    except Exception as error:
                        logger.debug(
                            "Songkick ticket enrichment failed for %s: %r",
                            event.event_id,
                            error,
                        )
                if self.db.performance_exists(event.event_id):
                    continue
                self.db.append_event(
                    feed_name="performance.announced",
                    event_type="performance_announced",
                    entity_id=artist.id,
                    payload=_performance_payload(artist, event, matched),
                    created_at=self.clock(),
                )
                emitted += 1
        self.db.set_cursor("songkick_events", None, run_at=self.clock())
        self._progress("songkick", "complete", artists=checked, emitted=emitted)
        return {"artists": checked, "emitted": emitted}

    # ------------------------------------------------------------------
    # Mixtape
    # ------------------------------------------------------------------
    def _library_sets(self) -> dict[str, Any]:
        collected = self.db.list_library({"collected"})
        wishlisted = self.db.list_library({"wishlisted"})
        following = self.db.list_library({"following"})
        blocked = self.db.blocked_artist_ids()
        owned_entities = {row["entity_id"] for row in collected + wishlisted}
        owned_tracks: set[str] = set()
        owned_albums: set[str] = set()
        collected_artists: set[str] = set()
        wished_artists: set[str] = set()
        for row in collected + wishlisted:
            entity = self.db.get_entity(row["entity_id"])
            if not entity:
                continue
            if entity["type"] == "track":
                owned_tracks.add(entity["id"])
            elif entity["type"] == "album":
                owned_albums.add(entity["id"])
                for track in entity["metadata"].get("tracks", []):
                    if track.get("id"):
                        owned_tracks.add(track["id"])
            metadata = entity["metadata"]
            performers = metadata.get("performers") or []
            if not performers and metadata.get("artist_id"):
                performers = [metadata["artist_id"]]
            if row["state"] == "collected":
                collected_artists.update(performers)
            else:
                wished_artists.update(performers)
        followed_artists = {row["entity_id"] for row in following}
        return {
            "collected": collected,
            "wishlisted": wishlisted,
            "following": following,
            "blocked": blocked,
            "owned_entities": owned_entities,
            "owned_tracks": owned_tracks,
            "owned_albums": owned_albums,
            "collected_artists": collected_artists - blocked,
            "wished_artists": wished_artists - blocked,
            "followed_artists": followed_artists - blocked,
            "followed_only": followed_artists - collected_artists - wished_artists - blocked,
        }

    def _tag_histogram(self, collected_rows: list[dict[str, Any]]) -> dict[str, float]:
        histogram: dict[str, float] = defaultdict(float)
        weights = self.config.tag_weights
        for row in collected_rows:
            entity = self.db.get_entity(row["entity_id"])
            if not entity:
                continue
            for tag in entity["metadata"].get("tags") or []:
                histogram[tag] += 1.0 + float(weights.get(tag, 0.0))
            for track in entity["metadata"].get("tracks", []):
                for tag in track.get("tags") or []:
                    histogram[tag] += 1.0 + float(weights.get(tag, 0.0))
        return dict(histogram)

    async def _candidate_from_item(
        self,
        item: CollectionItem,
        *,
        reason: dict[str, Any],
        sets: dict[str, Any],
        cache: dict[tuple[str, int], AlbumData | TrackData],
        candidates: dict[str, dict[str, Any]],
        histogram: dict[str, float],
    ) -> None:
        if item.band_id and f"bc_artist_{item.band_id}" in sets["blocked"]:
            return
        if item.entity_id in sets["owned_entities"]:
            return
        try:
            release = await self._fetch_release(item, cache)
        except Exception as error:
            logger.debug("candidate fetch failed for %s: %r", item.entity_id, error)
            return
        if isinstance(release, AlbumData):
            if release.id in sets["owned_albums"]:
                return
            artist_id = release.artist.id
            if artist_id in sets["blocked"]:
                return
            tracks = release.tracks
            release_tags = list(release.tags)
            album_id = release.id
            album_title = release.title
            artwork = release.artwork_url
            purchase = release.url
        else:
            if release.id in sets["owned_tracks"]:
                return
            artist_id = release.artist.id if release.artist else ""
            if artist_id in sets["blocked"]:
                return
            tracks = [release]
            release_tags = list(release.tags)
            album_id = (
                f"bc_album_{release.album_id}" if release.album_id else None
            )
            album_title = release.album_title
            artwork = release.artwork_url
            purchase = release.url
        for track in tracks:
            if not track.streaming_url:
                continue
            if track.id in sets["owned_tracks"] or track.id in sets["owned_entities"]:
                continue
            if track.id in candidates:
                existing = candidates[track.id]
                if existing["reason"].get("type") != "fan_overlap" and reason.get(
                    "type"
                ) == "fan_overlap":
                    existing["reason"] = reason
                continue
            tags = list(dict.fromkeys(release_tags + list(track.tags)))
            matched = [tag for tag in tags if tag in histogram][:5]
            similarity = _cosine({tag: 1.0 for tag in tags}, histogram)
            score = similarity + float(reason.get("shared_items", 0)) * float(
                self.config.mixtape.fan_overlap_boost
            )
            if reason.get("type") == "followed_only":
                score += 0.05
            candidates[track.id] = {
                "track": track,
                "album_id": album_id,
                "album_title": album_title,
                "artwork_url": artwork,
                "purchase_url": purchase,
                "reason": {
                    **reason,
                    "matched_tags": matched,
                    "score": round(score, 6),
                },
                "score": score,
            }

    async def generate_mixtape(self) -> dict[str, Any]:
        self._progress("mixtape", "candidates", candidates=0)
        sets = self._library_sets()
        histogram = self._tag_histogram(sets["collected"])
        candidates: dict[str, dict[str, Any]] = {}
        cache: dict[tuple[str, int], AlbumData | TrackData] = {}

        # 1. Catalog deep-dive: unowned releases by collected artists.
        collected_artists = sorted(sets["collected_artists"])
        logger.info("mixtape: catalog deep-dive across %d artists", len(collected_artists))
        for index, artist_id in enumerate(collected_artists, 1):
            entity = self.db.get_entity(artist_id)
            if not entity:
                continue
            name = (entity.get("metadata") or {}).get("name") or artist_id
            self._progress(
                "mixtape",
                "catalog",
                artists_total=len(collected_artists),
                artists_done=index - 1,
                candidates=len(candidates),
            )
            try:
                releases = await self.bandcamp.get_artist_releases(
                    int(entity["external_id"])
                )
            except Exception as error:
                logger.debug("deep dive failed for %s: %r", artist_id, error)
                continue
            logger.info(
                "mixtape: catalog [%d/%d] %s (%d releases)",
                index,
                len(collected_artists),
                name,
                len(releases),
            )
            for release in releases[: self.config.mixtape.catalog_candidate_limit]:
                item = CollectionItem(
                    item_type=release.item_type,
                    item_id=release.item_id,
                    band_id=release.band_id,
                    tralbum_id=release.item_id,
                    tralbum_type="t" if release.item_type == "track" else "a",
                    band_name=release.band_name,
                    title=release.title,
                    url=release.url,
                )
                await self._candidate_from_item(
                    item,
                    reason={"type": "catalog_deep_dive", "shared_items": 0},
                    sets=sets,
                    cache=cache,
                    candidates=candidates,
                    histogram=histogram,
                )

        # 2. Followed-only artists.
        followed_only = sorted(sets["followed_only"])
        logger.info("mixtape: followed-only scan across %d artists", len(followed_only))
        for index, artist_id in enumerate(followed_only, 1):
            entity = self.db.get_entity(artist_id)
            if not entity:
                continue
            name = (entity.get("metadata") or {}).get("name") or artist_id
            self._progress(
                "mixtape",
                "followed_only",
                artists_total=len(followed_only),
                artists_done=index - 1,
                candidates=len(candidates),
            )
            try:
                releases = await self.bandcamp.get_artist_releases(
                    int(entity["external_id"])
                )
            except Exception as error:
                logger.debug("followed-only failed for %s: %r", artist_id, error)
                continue
            logger.info(
                "mixtape: followed-only [%d/%d] %s (%d releases)",
                index,
                len(followed_only),
                name,
                len(releases),
            )
            for release in releases[: self.config.mixtape.catalog_candidate_limit]:
                item = CollectionItem(
                    item_type=release.item_type,
                    item_id=release.item_id,
                    band_id=release.band_id,
                    tralbum_id=release.item_id,
                    tralbum_type="t" if release.item_type == "track" else "a",
                    band_name=release.band_name,
                    title=release.title,
                    url=release.url,
                )
                await self._candidate_from_item(
                    item,
                    reason={"type": "followed_only", "shared_items": 0},
                    sets=sets,
                    cache=cache,
                    candidates=candidates,
                    histogram=histogram,
                )

        # 3. Fan overlap over the most recent collected albums.
        recent_albums = [
            row
            for row in sets["collected"]
            if (self.db.get_entity(row["entity_id"]) or {}).get("type") == "album"
        ][: self.config.mixtape.recent_albums]
        support: dict[int, set[str]] = defaultdict(set)
        for row in recent_albums:
            entity = self.db.get_entity(row["entity_id"])
            if not entity:
                continue
            try:
                supporters = await self.bandcamp.get_supporters(
                    int(entity["external_id"]),
                    int(entity["metadata"].get("artist", {}).get("external_id") or 0)
                    or None,
                )
            except Exception as error:
                logger.debug("supporters failed for %s: %r", row["entity_id"], error)
                continue
            for supporter in supporters:
                support[supporter.fan_id].add(entity["id"])
        blocked_fans = self.db.blocked_fan_ids()
        qualified = {
            fan_id: albums
            for fan_id, albums in support.items()
            if len(albums) >= self.config.mixtape.min_shared_albums
            and str(fan_id) not in blocked_fans
        }
        for fan_id, albums in sorted(qualified.items(), key=lambda pair: -len(pair[1]))[:50]:
            try:
                fan_items = await self.bandcamp.get_fan_collection(fan_id)
            except Exception as error:
                logger.debug("fan collection failed for %s: %r", fan_id, error)
                continue
            for item in fan_items:
                await self._candidate_from_item(
                    item,
                    reason={
                        "type": "fan_overlap",
                        "shared_items": len(albums),
                    },
                    sets=sets,
                    cache=cache,
                    candidates=candidates,
                    histogram=histogram,
                )

        cooldown = self.db.recent_track_ids(
            "mixtape.track_suggested",
            self.config.mixtape.cooldown_days,
            now=self.clock(),
        )
        ranked = sorted(
            (
                candidate
                for track_id, candidate in candidates.items()
                if track_id not in cooldown
            ),
            key=lambda candidate: (-candidate["score"], candidate["track"].external_id),
        )[: self.config.mixtape.batch_size]

        for candidate in ranked:
            track: TrackData = candidate["track"]
            payload = {
                "source": "mixtape",
                "track": {
                    **_track_payload(track),
                    "album_id": candidate["album_id"],
                    "album_title": candidate["album_title"],
                    "artist": (
                        track.artist.name if track.artist else ""
                    ),
                    "artist_id": track.artist.id if track.artist else None,
                    "artwork_url": candidate["artwork_url"],
                    "purchase_url": candidate["purchase_url"],
                },
                "recommendation_reason": candidate["reason"],
            }
            self.db.append_event(
                feed_name="mixtape.track_suggested",
                event_type="track_suggested",
                entity_id=track.id,
                payload=payload,
                created_at=self.clock(),
            )
        self.db.set_cursor("mixtape", None, run_at=self.clock())
        self._progress(
            "mixtape", "complete", candidates=len(candidates), emitted=len(ranked)
        )
        return {"candidates": len(candidates), "emitted": len(ranked)}

    # ------------------------------------------------------------------
    # Blocklists and orchestration
    # ------------------------------------------------------------------
    def block_artist(self, artist_id: str, reason: str | None = None) -> None:
        entity = self.db.get_entity(artist_id)
        if entity is None:
            external = artist_id.rsplit("_", 1)[-1]
            self.db.upsert_entity(
                entity_id=artist_id,
                kind="artist",
                external_id=external,
                metadata={
                    "id": artist_id,
                    "type": "artist",
                    "external_id": external,
                    "name": "",
                    "url": None,
                    "bio": None,
                    "location": None,
                    "external_links": {},
                    "songkick_url": None,
                    "tags": [],
                },
                content_hash=sha256_of({"id": artist_id}),
                now=self.clock(),
            )
        self.db.set_library_state(
            artist_id, "blocked", is_preorder=False, synced_at=self.clock()
        )

    def unblock_artist(self, artist_id: str) -> None:
        row = self.db.get_library_item(artist_id)
        if row and row["state"] == "blocked":
            self.db.delete_library_item(artist_id)

    async def sync_all(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        result["library"] = await self.sync_library()
        result["fan_feed"] = await self.sync_fan_feed()
        result["preorders"] = await self.sync_preorders()
        result["performances"] = await self.sync_performances()
        result["mixtape"] = await self.generate_mixtape()
        return result

    def status(self) -> dict[str, Any]:
        return {
            "entities": self.db.entity_count(),
            "library": self.db.library_counts(),
            "events": self.db.event_counts(),
            "last_event_at": self.db.last_event_at(),
            "cursors": self.db.list_cursors(),
            "seed_artists": len(self.db.seed_artist_ids()),
            "sync": self.sync_progress,
        }
