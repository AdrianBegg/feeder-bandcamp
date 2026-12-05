"""Real Bandcamp HTTP gateway.

Bandcamp has no official public API. The endpoints used here are the same
mobile/fan endpoints the web and mobile clients use. They are isolated behind
the gateway protocol so the rest of Bandcamp Feeder can be tested without network
access.

The three upstream capabilities requested in the intent are implemented here:
artist external links + Songkick URL, supporter IDs, and authenticated
wishlist/follow writes with CSRF crumb extraction.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlparse

import httpx
import requests

from .http_client import AsyncRequestsSession
from .models import (
    AlbumData,
    ArtistData,
    CollectionItem,
    FeedItem,
    FollowingItem,
    PerformanceEvent,
    Supporter,
    TrackData,
    parse_datetime,
)
from .rate_limit import RateLimiter, RetryPolicy, TokenBucket, backoff_delay, parse_retry_after

logger = logging.getLogger(__name__)

API = "https://bandcamp.com/api"
IMAGE_BASE = "https://f4.bcbits.com/img/"


class BandcampError(RuntimeError):
    pass


class _AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href is not None:
            self.anchors.append((self._href, " ".join(self._text).strip()))
            self._href = None
            self._text = []


def _image(prefix: str, image_id: Any, ext: str = "jpg") -> str | None:
    try:
        value = int(image_id)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return f"{IMAGE_BASE}{prefix}{value}_0.{ext}"


def _streaming_url(value: Any) -> tuple[str | None, dict[str, str]]:
    if isinstance(value, str):
        return value or None, {"unknown": value} if value else {}
    if isinstance(value, dict):
        urls = {str(key): str(url) for key, url in value.items() if url}
        if not urls:
            return None, {}
        for preferred in ("mp3-128", "mp3-320", "flac", "aac-hi"):
            if preferred in urls:
                return urls[preferred], urls
        return next(iter(urls.values())), urls
    return None, {}


def _format_ticket_price(amount: Any, currency: Any) -> str | None:
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    code = str(currency or "").upper()
    symbol = {"EUR": "€", "USD": "$", "GBP": "£", "JPY": "¥"}.get(code)
    if symbol:
        return f"{symbol}{value:.2f}"
    return f"{value:.2f} {code}".strip()


def _tags(value: Any) -> list[str]:
    if not value:
        return []
    result: list[str] = []
    for tag in value:
        if isinstance(tag, str):
            result.append(tag)
        elif isinstance(tag, dict) and tag.get("name"):
            result.append(str(tag["name"]))
    return list(dict.fromkeys(result))


def _artist_from_payload(data: dict[str, Any], *, url: str | None = None) -> ArtistData:
    subdomain = None
    hints = data.get("url_hints") or {}
    if isinstance(hints, dict):
        subdomain = hints.get("subdomain")
    band_url = url or data.get("bandcamp_url") or data.get("url")
    if not band_url and subdomain:
        band_url = f"https://{subdomain}.bandcamp.com"
    return ArtistData(
        external_id=int(data.get("band_id") or data.get("id") or 0),
        name=str(data.get("band_name") or data.get("name") or ""),
        url=band_url,
        bio=data.get("bio"),
        location=data.get("location_text") or data.get("location"),
        image_url=_image("000", data.get("image_id") or data.get("bio_image_id"), "jpg"),
        tags=_tags(data.get("tags")),
        subdomain=subdomain,
        is_label=bool(data.get("is_label")),
    )


def _normalize_songkick(url: str) -> str | None:
    parsed = urlparse(url)
    if "songkick.com" not in parsed.netloc.lower():
        return None
    path = parsed.path.rstrip("/")
    if "/artists/" not in path:
        return None
    return f"https://www.songkick.com{path}"


def extract_artist_links(html: str) -> tuple[dict[str, str], str | None]:
    parser = _AnchorParser()
    try:
        parser.feed(html)
    except Exception:  # pragma: no cover - html.parser is forgiving
        pass
    links: dict[str, str] = {}
    songkick_url: str | None = None
    for href, _text in parser.anchors:
        if not href or href.startswith(("javascript:", "mailto:", "#")):
            continue
        candidate = href if href.startswith(("http://", "https://")) else None
        if not candidate:
            continue
        parsed = urlparse(candidate)
        host = parsed.netloc.lower().removeprefix("www.")
        if "instagram.com" in host:
            links.setdefault("instagram", candidate)
        elif host in {"youtube.com", "m.youtube.com", "youtu.be"}:
            links.setdefault("youtube", candidate)
        elif "songkick.com" in host:
            normalized = _normalize_songkick(candidate)
            if normalized:
                songkick_url = normalized
                links.setdefault("songkick", normalized)
        elif host.endswith("bandcamp.com"):
            continue
        elif host in {
            "facebook.com",
            "twitter.com",
            "x.com",
            "tiktok.com",
            "tumblr.com",
            "spotify.com",
            "open.spotify.com",
        }:
            continue
        else:
            links.setdefault("website", candidate)
    if songkick_url is None:
        match = re.search(
            r"https?://(?:www\.)?songkick\.com/artists/[^\s\"'<>]+", html, re.I
        )
        if match:
            normalized = _normalize_songkick(match.group(0))
            if normalized:
                songkick_url = normalized
                links.setdefault("songkick", normalized)
    return links, songkick_url


class _Http:
    def __init__(
        self,
        client: Any,
        bucket: TokenBucket,
        *,
        max_retries: int = 5,
        backoff_base: float = 5.0,
        backoff_factor: float = 2.0,
        backoff_max: float = 300.0,
        sleep=asyncio.sleep,
    ) -> None:
        self.client = client
        self.bucket = bucket
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_factor = backoff_factor
        self.backoff_max = backoff_max
        self.sleep = sleep

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        last: Any = None
        for attempt in range(self.max_retries + 1):
            await self.bucket.acquire()
            try:
                response = await self.client.request(method, url, **kwargs)
            except (httpx.TransportError, requests.RequestException):
                if attempt >= self.max_retries:
                    raise
                await self.sleep(
                    backoff_delay(
                        attempt,
                        base=self.backoff_base,
                        factor=self.backoff_factor,
                        maximum=self.backoff_max,
                    )
                )
                continue
            if response.status_code == 429:
                last = response
                if attempt >= self.max_retries:
                    response.raise_for_status()
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                await self.sleep(
                    backoff_delay(
                        attempt,
                        base=self.backoff_base,
                        factor=self.backoff_factor,
                        maximum=self.backoff_max,
                        retry_after=retry_after,
                    )
                )
                continue
            if response.status_code >= 500:
                last = response
                if attempt >= self.max_retries:
                    response.raise_for_status()
                await self.sleep(
                    backoff_delay(
                        attempt,
                        base=self.backoff_base,
                        factor=self.backoff_factor,
                        maximum=self.backoff_max,
                    )
                )
                continue
            return response
        assert last is not None
        return last


class BandcampHTTPGateway:
    def __init__(
        self,
        *,
        identity_token: str = "",
        user_agent: str = "BandcampFeeder/0.1",
        limiter: RateLimiter | None = None,
        client: Any | None = None,
        sleep=asyncio.sleep,
    ) -> None:
        self.identity_token = identity_token
        self._own_client = client is None
        headers = {"User-Agent": user_agent, "Accept": "application/json, text/html"}
        self.client = client or AsyncRequestsSession(headers=headers, timeout=30.0)
        if identity_token:
            self.client.cookies.set("identity", identity_token, domain=".bandcamp.com")
        limiter = limiter or RateLimiter(
            TokenBucket(2.0, 3, sleep=sleep), TokenBucket(2.0, 3, sleep=sleep)
        )
        self.http = _Http(
            self.client,
            limiter.bandcamp,
            sleep=sleep,
        )
        self._fan_id: int | None = None
        self._crumb: str | None = None

    def set_identity_token(self, token: str) -> None:
        """Apply a new cookie without rebuilding the gateway."""
        self.identity_token = token
        if token:
            self.client.cookies.set("identity", token, domain=".bandcamp.com")
        elif hasattr(self.client.cookies, "delete"):
            self.client.cookies.delete("identity", domain=".bandcamp.com")
        else:
            self.client.cookies.clear(
                domain=".bandcamp.com", path="/", name="identity"
            )
        self._fan_id = None
        self._crumb = None

    async def close(self) -> None:
        if self._own_client:
            await self.client.aclose()

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------
    async def _json(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        response = await self.http.request(method, url, **kwargs)
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if "text/html" in content_type.lower():
            sample = response.text[:4000]
            if "Client Challenge" in sample or "JavaScript is disabled" in sample:
                raise BandcampError(
                    "Bandcamp returned an anti-bot HTML challenge instead of JSON "
                    f"for {url}. Retry later or rebuild Bandcamp Feeder with the current "
                    "runtime image."
                )
            raise BandcampError(
                f"expected JSON from {url}, got {content_type or 'an HTML page'}"
            )
        try:
            data = response.json()
        except ValueError as error:
            raise BandcampError(f"non-JSON response from {url}") from error
        if not isinstance(data, dict):
            raise BandcampError(f"unexpected JSON shape from {url}")
        if data.get("error"):
            raise BandcampError(str(data.get("error_message") or data["error"]))
        return data

    async def _text(self, method: str, url: str, **kwargs: Any) -> str:
        response = await self.http.request(method, url, **kwargs)
        response.raise_for_status()
        return response.text

    async def _fan_id_value(self) -> int:
        if self._fan_id is not None:
            return self._fan_id
        if not self.identity_token:
            raise BandcampError("BANDCAMP_IDENTITY_TOKEN is required")
        data = await self._json("GET", f"{API}/fan/2/collection_summary")
        fan_id = data.get("fan_id")
        if not fan_id:
            raise BandcampError("could not determine fan_id from collection summary")
        self._fan_id = int(fan_id)
        return self._fan_id

    async def _crumb_value(self) -> str:
        if self._crumb:
            return self._crumb
        html = await self._text("GET", "https://bandcamp.com/")
        patterns = (
            r'"crumb"\s*:\s*"([^"]+)"',
            r"data-crumb=[\"']([^\"']+)[\"']",
            r"Bandcamp\.crumb\s*=\s*[\"']([^\"']+)[\"']",
        )
        for pattern in patterns:
            match = re.search(pattern, html)
            if match:
                self._crumb = match.group(1)
                return self._crumb
        raise BandcampError("could not extract Bandcamp CSRF crumb")

    # ------------------------------------------------------------------
    # Library
    # ------------------------------------------------------------------
    async def _collection_items(
        self, kind: str, fan_id: int | None = None, *, count: int = 50
    ) -> list[CollectionItem]:
        if fan_id is None:
            fan_id = await self._fan_id_value()
        token = f"{int(time.time())}:0:a::"
        items: list[CollectionItem] = []
        for _page in range(200):
            data = await self._json(
                "POST",
                f"{API}/fancollection/1/{kind}",
                json={"fan_id": fan_id, "older_than_token": token, "count": count},
            )
            raw_items = data.get("items") or []
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                tralbum_type = raw.get("tralbum_type")
                item = CollectionItem(
                    item_type=str(raw.get("item_type") or ""),
                    item_id=int(raw.get("item_id") or 0),
                    band_id=int(raw.get("band_id") or 0),
                    tralbum_id=int(raw["tralbum_id"]) if raw.get("tralbum_id") else None,
                    tralbum_type=str(tralbum_type) if tralbum_type else None,
                    band_name=str(raw.get("band_name") or ""),
                    title=str(raw.get("item_title") or raw.get("album_title") or ""),
                    url=raw.get("item_url"),
                    art_url=_image("a", raw.get("item_art_id") or raw.get("art_id")),
                    is_preorder=bool(raw.get("is_preorder")),
                    token=raw.get("token"),
                )
                if item.item_id:
                    items.append(item)
            if not data.get("more_available") or not raw_items:
                break
            last = raw_items[-1]
            token = last.get("token") or data.get("last_token")
            if not token:
                break
        return items

    async def get_collection(self) -> list[CollectionItem]:
        return await self._collection_items("collection_items")

    async def get_wishlist(self) -> list[CollectionItem]:
        return await self._collection_items("wishlist_items")

    async def get_fan_collection(self, fan_id: int) -> list[CollectionItem]:
        return await self._collection_items("collection_items", fan_id=fan_id)

    async def get_following(self) -> list[FollowingItem]:
        fan_id = await self._fan_id_value()
        token = f"{int(time.time())}:0:a::"
        result: list[FollowingItem] = []
        for _page in range(200):
            data = await self._json(
                "POST",
                f"{API}/fancollection/1/following_bands",
                json={"fan_id": fan_id, "older_than_token": token, "count": 50},
            )
            raw_items = data.get("followeers") or []
            for raw in raw_items:
                if not isinstance(raw, dict) or not raw.get("band_id"):
                    continue
                hints = raw.get("url_hints") or {}
                subdomain = hints.get("subdomain") if isinstance(hints, dict) else None
                result.append(
                    FollowingItem(
                        band_id=int(raw["band_id"]),
                        name=str(raw.get("name") or ""),
                        url=(
                            f"https://{subdomain}.bandcamp.com" if subdomain else None
                        ),
                        location=raw.get("location"),
                        token=raw.get("token"),
                    )
                )
            if not data.get("more_available") or not raw_items:
                break
            token = raw_items[-1].get("token") or data.get("last_token")
            if not token:
                break
        return result

    async def get_feed(self, older_than: int | None = None) -> list[FeedItem]:
        fan_id = await self._fan_id_value()
        data = await self._json(
            "POST",
            "https://bandcamp.com/fan_dash_feed_updates",
            data={
                "fan_id": str(fan_id),
                "older_than": str(older_than or int(time.time())),
            },
        )
        stories = data.get("stories") or []
        result: list[FeedItem] = []
        for story in stories:
            if not isinstance(story, dict):
                continue
            track_id = story.get("track_id")
            item_type = "track" if track_id else "album"
            item_id = track_id or story.get("item_id") or story.get("tralbum_id")
            if not item_id:
                continue
            result.append(
                FeedItem(
                    story_type=str(story.get("story_type") or "new_release"),
                    item_type=item_type,
                    item_id=int(item_id),
                    band_id=int(story.get("band_id") or 0),
                    band_name=str(story.get("band_name") or ""),
                    title=str(story.get("item_title") or story.get("album_title") or ""),
                    url=story.get("item_url") or story.get("track_url"),
                    art_url=_image("a", story.get("art_id")),
                    release_date=parse_datetime(story.get("release_date")),
                    track_id=int(track_id) if track_id else None,
                    track_title=story.get("track_title"),
                    streaming_url=_streaming_url(story.get("streaming_url"))[0],
                )
            )
        return result

    # ------------------------------------------------------------------
    # Releases and artists
    # ------------------------------------------------------------------
    async def get_album(self, album_id: int, band_id: int | None = None) -> AlbumData:
        params: dict[str, Any] = {
            "tralbum_id": album_id,
            "tralbum_type": "a",
        }
        if band_id:
            params["band_id"] = band_id
        data = await self._json("GET", f"{API}/mobile/24/tralbum_details", params=params)
        return self._parse_album(data, fallback_id=album_id, band_id=band_id)

    async def get_track(self, track_id: int, band_id: int | None = None) -> TrackData:
        params: dict[str, Any] = {
            "tralbum_id": track_id,
            "tralbum_type": "t",
        }
        if band_id:
            params["band_id"] = band_id
        data = await self._json("GET", f"{API}/mobile/24/tralbum_details", params=params)
        return self._parse_track(data, fallback_id=track_id, band_id=band_id)

    def _parse_album(
        self, data: dict[str, Any], *, fallback_id: int, band_id: int | None
    ) -> AlbumData:
        # The album payload nests the page owner under "band" (band_id, name,
        # location, bio). Using the top-level payload here leaves the owner name
        # empty and forces a fuzzy name search for every release.
        band = data.get("band")
        owner_payload = band if isinstance(band, dict) else data
        owner = _artist_from_payload(owner_payload, url=data.get("bandcamp_url"))
        if not owner.external_id and band_id:
            owner.external_id = band_id
        release_date = parse_datetime(data.get("release_date"))
        album = AlbumData(
            external_id=int(data.get("id") or data.get("tralbum_id") or fallback_id),
            title=str(data.get("album_title") or data.get("title") or ""),
            artist=owner,
            url=data.get("bandcamp_url") or data.get("album_url") or data.get("url"),
            artwork_url=_image("a", data.get("art_id")),
            release_date=release_date,
            tags=_tags(data.get("tags")),
            about=data.get("about"),
            is_preorder=bool(data.get("is_preorder")),
            tralbum_artist=data.get("tralbum_artist"),
            supporters=[],
            release_type="album",
        )
        album.tracks = [
            self._parse_track(
                raw,
                fallback_id=int(raw.get("track_id") or raw.get("id") or 0),
                band_id=owner.external_id,
                album=album,
            )
            for raw in (data.get("tracks") or [])
            if isinstance(raw, dict)
        ]
        return album

    def _parse_track(
        self,
        data: dict[str, Any],
        *,
        fallback_id: int,
        band_id: int | None,
        album: AlbumData | None = None,
    ) -> TrackData:
        band = data.get("band")
        owner_payload = band if isinstance(band, dict) else data
        owner = _artist_from_payload(owner_payload, url=data.get("bandcamp_url"))
        if not owner.external_id and band_id:
            owner.external_id = band_id
            owner.name = owner.name or (album.artist.name if album else "")
        streaming, urls = _streaming_url(data.get("streaming_url"))
        track_id = int(data.get("track_id") or data.get("id") or fallback_id)
        return TrackData(
            external_id=track_id,
            title=str(data.get("title") or ""),
            artist=owner if owner.external_id else (album.artist if album else None),
            album_id=album.external_id if album else data.get("album_id"),
            album_title=album.title if album else data.get("album_title"),
            url=data.get("track_url") or data.get("url") or data.get("bandcamp_url"),
            duration=float(data["duration"]) if data.get("duration") else None,
            track_number=int(data.get("track_num") or 0),
            streaming_url=streaming,
            streaming_urls=urls,
            artwork_url=_image("a", data.get("art_id"))
            or (album.artwork_url if album else None),
            tags=_tags(data.get("tags")) or (album.tags if album else []),
            tralbum_artist=data.get("tralbum_artist")
            or (album.tralbum_artist if album else None),
        )

    async def get_artist(self, artist_id: int) -> ArtistData:
        data = await self._json(
            "POST", f"{API}/mobile/24/band_details", json={"band_id": artist_id}
        )
        payload = data.get("band", data)
        artist = _artist_from_payload(payload)
        if not artist.external_id:
            artist.external_id = artist_id
        if not artist.url:
            artist.url = data.get("bandcamp_url")
        if artist.url:
            try:
                html = await self._text("GET", artist.url)
                links, songkick = extract_artist_links(html)
                artist.external_links = links
                artist.songkick_url = songkick
            except Exception as error:  # profile links are best-effort
                logger.debug("could not parse artist profile for %s: %r", artist_id, error)
        return artist

    async def get_artist_releases(self, artist_id: int) -> list[FeedItem]:
        data = await self._json(
            "POST", f"{API}/mobile/24/band_details", json={"band_id": artist_id}
        )
        releases: list[FeedItem] = []
        for raw in data.get("discography") or []:
            if not isinstance(raw, dict):
                continue
            item_type = "track" if raw.get("item_type") == "track" else "album"
            item_id = raw.get("item_id") or raw.get("tralbum_id") or raw.get("id")
            if not item_id:
                continue
            releases.append(
                FeedItem(
                    story_type="discography",
                    item_type=item_type,
                    item_id=int(item_id),
                    band_id=artist_id,
                    band_name=str(raw.get("band_name") or ""),
                    title=str(raw.get("title") or raw.get("item_title") or ""),
                    url=raw.get("item_url") or raw.get("url"),
                    art_url=_image("a", raw.get("art_id")),
                    release_date=parse_datetime(raw.get("release_date")),
                )
            )
        return releases

    async def search_artist(self, name: str) -> ArtistData | None:
        data = await self._json(
            "GET",
            f"{API}/fuzzysearch/1/app_autocomplete",
            params={"q": name.replace(",", " "), "param_with_locations": "true"},
        )
        wanted = name.strip().casefold()
        for raw in data.get("results") or []:
            if not isinstance(raw, dict) or raw.get("type") != "b":
                continue
            if str(raw.get("name") or "").strip().casefold() != wanted:
                continue
            artist = ArtistData(
                external_id=int(raw.get("id") or raw.get("band_id") or 0),
                name=str(raw.get("name") or ""),
                url=raw.get("url"),
                location=raw.get("location"),
                image_url=_image("000", raw.get("img_id")),
                tags=_tags(raw.get("tag_names")),
                is_label=bool(raw.get("is_label")),
            )
            if artist.external_id:
                return artist
        return None

    async def get_supporters(
        self, album_id: int, band_id: int | None = None
    ) -> list[Supporter]:
        token: str | None = None
        supporters: list[Supporter] = []
        for _page in range(4):
            params: dict[str, Any] = {
                "tralbum_id": album_id,
                "tralbum_type": "a",
                "count": 20,
            }
            if token:
                params["older_than_token"] = token
            try:
                data = await self._json(
                    "GET", f"{API}/tralbumcollectors/2/thumbs", params=params
                )
            except Exception:
                break
            for raw in data.get("results") or []:
                if not isinstance(raw, dict):
                    continue
                fan_id = raw.get("fan_id") or raw.get("id")
                if not fan_id:
                    continue
                supporters.append(
                    Supporter(
                        fan_id=int(fan_id),
                        name=str(raw.get("name") or raw.get("fan_name") or ""),
                        url=raw.get("url") or raw.get("trackpipe_url"),
                    )
                )
            if len(supporters) >= 50 or not data.get("more_available"):
                break
            token = data.get("last_token")
            if not token:
                break
        return supporters[:50]

    async def resolve_streaming_url(self, track_id: int) -> str | None:
        try:
            data = await self._json(
                "POST", f"{API}/stream/1/refresh", json={"track_id": track_id}
            )
            url, _ = _streaming_url(data.get("url") or data.get("streaming_url"))
            if url:
                return url
        except Exception:
            pass
        try:
            track = await self.get_track(track_id)
            return track.streaming_url
        except Exception as error:
            logger.debug("could not refresh stream for %s: %r", track_id, error)
            return None

    # ------------------------------------------------------------------
    # Authenticated writes
    # ------------------------------------------------------------------
    async def wishlist_item(
        self, item_id: int, item_type: str, band_id: int | None = None
    ) -> None:
        crumb = await self._crumb_value()
        payload: dict[str, Any] = {
            "item_id": item_id,
            "item_type": "t" if item_type in {"t", "track"} else "a",
            "crumb": crumb,
        }
        if band_id:
            payload["band_id"] = band_id
        await self._json(
            "POST", f"{API}/fancollection/1/wishlist_item", json=payload
        )

    async def follow_band(self, band_id: int) -> None:
        crumb = await self._crumb_value()
        await self._json(
            "POST",
            f"{API}/fan/2/follow_band",
            json={"band_id": band_id, "action": "follow", "crumb": crumb},
        )


class SongkickHTTPGateway:
    """Keyless Songkick search and LD+JSON event extraction."""

    def __init__(
        self,
        *,
        user_agent: str = "BandcampFeeder/0.1",
        limiter: RateLimiter | None = None,
        client: httpx.AsyncClient | None = None,
        sleep=asyncio.sleep,
    ) -> None:
        self._own_client = client is None
        self.client = client or httpx.AsyncClient(
            headers={"User-Agent": user_agent, "Accept": "text/html"},
            follow_redirects=True,
            timeout=30.0,
        )
        limiter = limiter or RateLimiter(
            TokenBucket(2.0, 3, sleep=sleep), TokenBucket(2.0, 3, sleep=sleep)
        )
        self.http = _Http(self.client, limiter.songkick, sleep=sleep)

    async def close(self) -> None:
        if self._own_client:
            await self.client.aclose()

    async def _universal_search(self, query: str) -> dict[str, Any]:
        response = await self.http.request(
            "GET",
            "https://www.songkick.com/api/universal_search",
            params={"query": query},
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        data = response.json()
        attributes = (data.get("data") or {}).get("attributes") or {}
        return attributes.get("search_results") or {}

    async def find_artist_url(self, artist_name: str) -> str | None:
        """Resolve an artist ID through Songkick's JSON search API."""
        try:
            results = await self._universal_search(artist_name)
        except Exception as error:
            logger.debug("Songkick artist search failed for %s: %r", artist_name, error)
            return None
        wanted = artist_name.strip().casefold()
        for item in results.get("artists") or []:
            document = item.get("document") if isinstance(item, dict) else None
            if not isinstance(document, dict):
                continue
            name = str(document.get("display_name") or document.get("name") or "")
            if name.strip().casefold() != wanted:
                continue
            artist_id = document.get("primary_key_id") or document.get("id")
            if artist_id:
                return f"https://www.songkick.com/artists/{int(artist_id)}"
        return None

    async def get_events(
        self,
        artist_url: str,
        *,
        locations: list[str] | None = None,
        artist_name: str | None = None,
    ) -> list[PerformanceEvent]:
        """Find upcoming events through the Songkick JSON search API.

        The public Songkick API requires a paid key. The same JSON search
        endpoint used by the Songkick site is keyless and returns structured
        event documents; query it once per target city/country so events
        beyond the first search page are not missed.
        """
        match = re.search(r"/artists/(\d+)", artist_url)
        artist_id = int(match.group(1)) if match else None
        name = artist_name
        if not name:
            slug_match = re.search(r"/artists/\d+-([^/?#]+)", artist_url)
            name = slug_match.group(1).replace("-", " ") if slug_match else ""
        queries = [f"{name} {location}".strip() for location in (locations or [])]
        if not queries:
            queries = [name]
        queries = list(dict.fromkeys(query for query in queries if query))

        found: dict[str, PerformanceEvent] = {}
        failures = 0
        for query in queries:
            try:
                results = await self._universal_search(query)
            except Exception as error:
                failures += 1
                logger.warning("Songkick event search failed for %s: %r", query, error)
                continue
            for item in results.get("events") or []:
                document = item.get("document") if isinstance(item, dict) else None
                if not isinstance(document, dict):
                    continue
                if artist_id is not None and artist_id not in (
                    document.get("artist_ids") or []
                ):
                    continue
                event_id = document.get("primary_key_id") or document.get("id")
                if not event_id:
                    continue
                event_id = str(event_id)
                if event_id in found:
                    continue
                event_type = str(document.get("event_type") or "Concert")
                path = "festivals" if event_type.casefold() == "festival" else "concerts"
                found[event_id] = PerformanceEvent(
                    event_id=event_id,
                    title=str(document.get("name") or document.get("full_name") or ""),
                    start_date=parse_datetime(document.get("date")),
                    city=document.get("city_name"),
                    country=document.get("country_name"),
                    venue=document.get("venue_name"),
                    url=f"https://www.songkick.com/{path}/{event_id}",
                    artist_name=name,
                    raw=document,
                )
        if failures and failures == len(queries):
            raise RuntimeError("Songkick API search failed for all queries")
        return list(found.values())

    async def enrich_event(self, event: PerformanceEvent) -> PerformanceEvent:
        """Add ticket price/vendor details from schema.org JSON-LD.

        Songkick's keyless search API does not include offers. The event page
        exposes them as schema.org JSON-LD, and the ticket link as a vendor
        redirect. Both requests use the same rate-limited Songkick lane.
        """
        if not event.url:
            return event
        try:
            response = await self.http.request(
                "GET", event.url, headers={"Accept": "text/html"}
            )
            response.raise_for_status()
        except Exception as error:
            logger.debug("Songkick event detail failed for %s: %r", event.event_id, error)
            return event

        html = response.text
        for parsed in parse_songkick_events(html):
            if parsed.event_id != event.event_id:
                continue
            offer = next(
                (
                    value
                    for value in (parsed.raw.get("offers") or [])
                    if isinstance(value, dict)
                ),
                None,
            )
            if offer:
                amount = offer.get("lowPrice")
                if amount is None:
                    amount = offer.get("highPrice")
                if amount is None:
                    amount = offer.get("price")
                event.price_amount = (
                    float(amount) if isinstance(amount, (int, float)) else None
                )
                event.price_currency = offer.get("priceCurrency")
                event.price = _format_ticket_price(amount, event.price_currency)
            break

        link = re.search(
            r'<a\b[^>]*data-ticket-path="([^"]+)"[^>]*>', html, re.I | re.S
        )
        if link:
            path = link.group(1)
            title = re.search(r'title="([^"]+)"', link.group(0), re.I)
            if title:
                event.ticket_vendor = title.group(1)
            vendor_url = f"https://www.songkick.com{path}"
            try:
                redirect = await self.http.request(
                    "GET",
                    vendor_url,
                    headers={"Accept": "text/html"},
                    follow_redirects=False,
                )
                event.ticket_url = redirect.headers.get("location") or vendor_url
            except Exception as error:
                logger.debug(
                    "Songkick ticket redirect failed for %s: %r",
                    event.event_id,
                    error,
                )
                event.ticket_url = vendor_url
        return event


def _iter_ld_json(html: str) -> list[Any]:
    values: list[Any] = []
    pattern = re.compile(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        re.I | re.S,
    )
    for match in pattern.finditer(html):
        raw = match.group(1).strip()
        try:
            values.append(json.loads(raw))
        except ValueError:
            continue
    return values


def parse_songkick_events(html: str) -> list[PerformanceEvent]:
    events: list[PerformanceEvent] = []

    def visit(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item)
            return
        if not isinstance(value, dict):
            return
        if "@graph" in value:
            visit(value["@graph"])
        types = value.get("@type")
        if types == "MusicEvent" or (isinstance(types, list) and "MusicEvent" in types):
            location = value.get("location") or {}
            address = location.get("address") if isinstance(location, dict) else {}
            address = address if isinstance(address, dict) else {}
            url = value.get("url") or value.get("@id") or value.get("identifier")
            event_id = _songkick_event_id(url)
            if not event_id:
                return
            start = parse_datetime(value.get("startDate"))
            events.append(
                PerformanceEvent(
                    event_id=event_id,
                    title=str(value.get("name") or ""),
                    start_date=start,
                    city=address.get("addressLocality"),
                    country=address.get("addressCountry"),
                    venue=(location.get("name") if isinstance(location, dict) else None),
                    url=str(url) if url else None,
                    artist_name=_event_artist(value),
                    raw=value,
                )
            )

    for value in _iter_ld_json(html):
        visit(value)
    return events


def _event_artist(value: dict[str, Any]) -> str | None:
    performer = value.get("performer")
    if isinstance(performer, list) and performer:
        performer = performer[0]
    if isinstance(performer, dict):
        return performer.get("name")
    return None


def _songkick_event_id(value: Any) -> str | None:
    if not value:
        return None
    text = str(value)
    match = re.search(r"/concerts/(\d+)", text)
    if match:
        return match.group(1)
    match = re.search(r"(\d{5,})", text)
    if match:
        return match.group(1)
    return None
