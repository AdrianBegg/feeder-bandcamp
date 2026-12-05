"""OpenSubsonic facade.

The facade intentionally implements only the methods Bandcamp Feeder exposes. All
responses use the standard envelope and support both JSON and XML.
"""

from __future__ import annotations

import hashlib
import logging
import random
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from ..models import entity_id, parse_datetime, sha256_of, utcnow

logger = logging.getLogger(__name__)
router = APIRouter(tags=["subsonic"])

VERSION = "1.16.1"
MIXTAPE_ID = "mixtape-feed"
MIXTAPE_NAME = "Bandcamp Feeder Discovery Mixtape"


class SubsonicError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def _params(request: Request) -> dict[str, str]:
    values = {key: value for key, value in request.query_params.items()}
    if request.method == "POST":
        content_type = request.headers.get("content-type", "")
        if "form" in content_type:
            form = await request.form()
            values.update({key: str(value) for key, value in form.items()})
    return values


def _check_auth(params: dict[str, str], config: Any) -> None:
    username = params.get("u")
    if not username:
        raise SubsonicError(10, "Required parameter is missing: u")
    if username != config.subsonic.username:
        raise SubsonicError(40, "Wrong username or password")
    password = config.subsonic.password
    plain = params.get("p")
    if plain:
        if plain.startswith("enc:"):
            try:
                plain = bytes.fromhex(plain[4:]).decode("utf-8")
            except (ValueError, UnicodeDecodeError) as error:
                raise SubsonicError(40, "Wrong username or password") from error
        if plain == password:
            return
        raise SubsonicError(40, "Wrong username or password")
    token = params.get("t")
    salt = params.get("s")
    if token and salt:
        expected = hashlib.md5((password + salt).encode("utf-8")).hexdigest()
        if token == expected:
            return
        raise SubsonicError(40, "Wrong username or password")
    raise SubsonicError(10, "Required parameter is missing: t or p")


def _xml_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _xml_value(parent: ET.Element, key: str, value: Any) -> None:
    if isinstance(value, dict):
        element = ET.SubElement(parent, key)
        for child_key, child_value in value.items():
            if child_key.startswith("@"):
                element.set(child_key[1:], _xml_text(child_value))
            elif isinstance(child_value, list):
                for item in child_value:
                    _xml_value(element, child_key, item)
            elif child_value is not None:
                _xml_value(element, child_key, child_value)
    elif isinstance(value, list):
        for item in value:
            _xml_value(parent, key, item)
    elif value is not None:
        element = ET.SubElement(parent, key)
        element.text = _xml_text(value)


def _plain(value: Any) -> Any:
    """Strip XML attribute markers for the JSON representation."""
    if isinstance(value, dict):
        return {
            (key[1:] if key.startswith("@") else key): _plain(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def _response(
    params: dict[str, str],
    *,
    data: dict[str, Any] | None = None,
    error: SubsonicError | None = None,
) -> Response:
    body: dict[str, Any] = {}
    if data:
        body.update(data)
    root = ET.Element("subsonic-response")
    root.set("status", "failed" if error else "ok")
    root.set("version", VERSION)
    root.set("openSubsonic", "true")
    if error:
        ET.SubElement(
            root, "error", {"code": str(error.code), "message": error.message}
        )
    for key, value in body.items():
        _xml_value(root, key, value)
    if params.get("f", "xml").lower() == "json":
        payload: dict[str, Any] = {
            "status": "failed" if error else "ok",
            "version": VERSION,
            "openSubsonic": True,
        }
        if error:
            payload["error"] = {"code": error.code, "message": error.message}
        payload.update(_plain(body))
        return JSONResponse({"subsonic-response": payload})
    xml = ET.tostring(root, encoding="unicode")
    return Response(
        content='<?xml version="1.0" encoding="UTF-8"?>\n' + xml,
        media_type="application/xml",
    )


def _entity_external(entity: dict[str, Any]) -> int:
    return int(entity["external_id"])


def _track_artist_id(entity: dict[str, Any]) -> str | None:
    metadata = entity.get("metadata") or {}
    performers = metadata.get("performers") or []
    return metadata.get("artist_id") or (performers[0] if performers else None)


def _entry(event: dict[str, Any]) -> dict[str, Any] | None:
    payload = event.get("payload") or {}
    track = payload.get("track") or {}
    if not track.get("id"):
        return None
    duration = track.get("duration")
    return {
        "@id": track["id"],
        "@parent": track.get("album_id") or "",
        "@isDir": "false",
        "@title": track.get("title") or "",
        "@album": track.get("album_title") or "",
        "@artist": track.get("artist") or "",
        "@track": track.get("track_number") or 1,
        "@duration": int(duration) if duration else 0,
        "@coverArt": track.get("id"),
        "@suffix": "mp3",
        "@contentType": "audio/mpeg",
        "@isVideo": "false",
        "@type": "music",
        "@path": track.get("url") or "",
    }


def _playlist_entries(service: Any, limit: int = 50) -> list[dict[str, Any]]:
    blocked = service.db.blocked_artist_ids()
    entries: list[dict[str, Any]] = []
    for event in service.db.recent_mixtape_events(limit * 2):
        payload = event.get("payload") or {}
        track = payload.get("track") or {}
        artist_id = track.get("artist_id")
        if artist_id in blocked:
            continue
        entry = _entry(event)
        if entry:
            entries.append(entry)
        if len(entries) >= limit:
            break
    return entries


def _entity_metadata(entity: dict[str, Any] | None) -> dict[str, Any]:
    return (entity or {}).get("metadata") or {}


def _album_primary_artist_id(metadata: dict[str, Any]) -> str | None:
    performers = metadata.get("performers") or []
    return (performers[0] if performers else None) or metadata.get("artist_id")


def _album_artist_name(metadata: dict[str, Any]) -> str:
    return (
        metadata.get("display_artist")
        or (metadata.get("artist") or {}).get("name")
        or next(
            iter(metadata.get("performer_names") or []),
            "",
        )
        or "Unknown Artist"
    )


def _song_obj(
    track: dict[str, Any],
    *,
    album: dict[str, Any] | None = None,
    album_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    album_metadata = album_metadata or {}
    track_artist = (track.get("artist") or {}).get("name") or _album_artist_name(
        album_metadata
    )
    album_id = track.get("album_id") or (album or {}).get("id") or ""
    return {
        "@id": track.get("id") or "",
        "@parent": album_id,
        "@isDir": "false",
        "@title": track.get("title") or "",
        "@album": track.get("album_title")
        or album_metadata.get("title")
        or "",
        "@artist": track_artist,
        "@track": track.get("track_number") or 1,
        "@duration": int(track.get("duration") or 0),
        "@coverArt": album_id or track.get("id") or "",
        "@suffix": "mp3",
        "@contentType": "audio/mpeg",
        "@isVideo": "false",
        "@type": "music",
        "@path": track.get("url") or "",
    }


def _album_obj(
    entity: dict[str, Any], *, service: Any, include_songs: bool = False
) -> dict[str, Any]:
    metadata = _entity_metadata(entity)
    tracks = [
        track
        for track in (metadata.get("tracks") or [])
        if isinstance(track, dict)
    ]
    artist_id = _album_primary_artist_id(metadata) or ""
    album = {
        "@id": entity.get("id") or "",
        "@parent": artist_id,
        "@artist": _album_artist_name(metadata),
        "@title": metadata.get("title") or "",
        "@name": metadata.get("title") or "",
        "@album": metadata.get("title") or "",
        "@songCount": len(tracks),
        "@duration": sum(int(track.get("duration") or 0) for track in tracks),
        "@created": entity.get("updated_at") or "",
        "@coverArt": entity.get("id") or "",
        "@playCount": 0,
        "@genre": (metadata.get("tags") or [""])[0],
    }
    if include_songs:
        album["song"] = [
            _song_obj(track, album=entity, album_metadata=metadata)
            for track in tracks
        ]
    return album


def _album_entity_for_track(service: Any, track_entity: dict[str, Any]) -> dict[str, Any] | None:
    metadata = _entity_metadata(track_entity)
    album_id = metadata.get("album_id")
    if album_id:
        return service.db.get_entity(album_id)
    return None


def _library_albums(service: Any) -> list[dict[str, Any]]:
    blocked = service.db.blocked_artist_ids()
    albums: dict[str, dict[str, Any]] = {}
    for row in service.db.list_library({"collected", "wishlisted"}):
        entity = service.db.get_entity(row["entity_id"])
        if not entity:
            continue
        if entity["type"] == "track":
            entity = _album_entity_for_track(service, entity)
        if not entity or entity["type"] != "album":
            continue
        metadata = _entity_metadata(entity)
        performers = set(metadata.get("performers") or [])
        if metadata.get("artist_id"):
            performers.add(metadata["artist_id"])
        if performers & blocked:
            continue
        albums[entity["id"]] = entity
    return sorted(albums.values(), key=lambda item: _entity_metadata(item).get("title") or "")


def _library_tracks(service: Any) -> list[dict[str, Any]]:
    blocked = service.db.blocked_artist_ids()
    tracks: dict[str, dict[str, Any]] = {}
    for album in _library_albums(service):
        metadata = _entity_metadata(album)
        for track in metadata.get("tracks") or []:
            if isinstance(track, dict) and track.get("id"):
                if track.get("artist_id") in blocked:
                    continue
                tracks[track["id"]] = _song_obj(
                    track, album=album, album_metadata=metadata
                )
    for row in service.db.list_library({"collected", "wishlisted"}):
        entity = service.db.get_entity(row["entity_id"])
        if not entity or entity["type"] != "track":
            continue
        metadata = _entity_metadata(entity)
        if (metadata.get("artist_id") or "") in blocked:
            continue
        track = _song_obj(metadata)
        tracks[track["@id"]] = track
    return list(tracks.values())


def _library_artists(service: Any) -> list[dict[str, Any]]:
    albums = _library_albums(service)
    counts: dict[str, int] = {}
    for album in albums:
        metadata = _entity_metadata(album)
        for artist_id in {
            *(_entity_metadata(album).get("performers") or []),
            _album_primary_artist_id(metadata),
        }:
            if artist_id:
                counts[artist_id] = counts.get(artist_id, 0) + 1
    artists = []
    for entity_id_value in sorted(service.db.seed_artist_ids()):
        entity = service.db.get_entity(entity_id_value)
        if not entity:
            continue
        metadata = _entity_metadata(entity)
        name = metadata.get("name") or entity_id_value
        artists.append(
            {
                "@id": entity_id_value,
                "@name": name,
                "@albumCount": counts.get(entity_id_value, 0),
                "@coverArt": entity_id_value,
            }
        )
    return sorted(artists, key=lambda item: item["@name"].casefold())


def _artist_groups(artists: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for artist in artists:
        name = artist["@name"].strip()
        letter = name[0].upper() if name and name[0].isalpha() else "#"
        groups.setdefault(letter, []).append(artist)
    return [
        {"@name": letter, "artist": groups[letter]}
        for letter in sorted(groups)
    ]


@router.api_route("/rest/{method}", methods=["GET", "POST"])
async def subsonic(method: str, request: Request) -> Response:
    params = await _params(request)
    config = request.app.state.config
    service = request.app.state.service
    try:
        _check_auth(params, config)
        name = method.removesuffix(".view")
        if name == "ping":
            return _response(params, data={})
        if name == "getLicense":
            # XML clients expect these as attributes; _plain strips the marker
            # for the JSON representation.
            return _response(
                params, data={"license": {"@valid": True, "@email": ""}}
            )
        if name == "getPlaylists":
            entries = _playlist_entries(service, 50)
            return _response(
                params,
                data={
                    "playlists": {
                        "playlist": [
                            {
                                "@id": MIXTAPE_ID,
                                "@name": MIXTAPE_NAME,
                                "@owner": config.subsonic.username,
                                "@public": "false",
                                "@songCount": len(entries),
                                "@duration": sum(
                                    int(entry.get("@duration") or 0)
                                    for entry in entries
                                ),
                            }
                        ]
                    }
                },
            )
        if name == "getPlaylist":
            if params.get("id") != MIXTAPE_ID:
                raise SubsonicError(70, "Playlist not found")
            entries = _playlist_entries(service, 50)
            return _response(
                params,
                data={
                    "playlist": {
                        "@id": MIXTAPE_ID,
                        "@name": MIXTAPE_NAME,
                        "@owner": config.subsonic.username,
                        "@public": "false",
                        "@songCount": len(entries),
                        "@duration": sum(
                            int(entry.get("@duration") or 0) for entry in entries
                        ),
                        "entry": entries,
                    }
                },
            )
        if name == "getScanStatus":
            return _response(
                params,
                data={
                    "scanStatus": {
                        "@scanning": False,
                        "@count": sum(service.db.entity_count().values()),
                    }
                },
            )
        if name == "getMusicFolders":
            return _response(
                params,
                data={
                    "musicFolders": {
                        "musicFolder": [
                            {"@id": 1, "@name": "Bandcamp Feeder"}
                        ]
                    }
                },
            )
        if name == "getUser":
            return _response(
                params,
                data={
                    "user": {
                        "@username": config.subsonic.username,
                        "@email": "",
                        "@scrobblingEnabled": False,
                        "@adminRole": False,
                        "@settingsRole": False,
                        "@downloadRole": False,
                        "@uploadRole": False,
                        "@playlistRole": True,
                        "@coverArtRole": False,
                        "@commentRole": False,
                        "@podcastRole": False,
                        "@streamRole": True,
                        "@jukeboxRole": False,
                        "@shareRole": False,
                        "@videoConversionRole": False,
                    }
                },
            )
        if name in {"getArtists", "getIndexes"}:
            artists = _library_artists(service)
            indexes = _artist_groups(artists)
            if name == "getArtists":
                return _response(
                    params,
                    data={
                        "artists": {
                            "@ignoredArticles": "The El La Los Las Le Les",
                            "index": indexes,
                        }
                    },
                )
            return _response(
                params,
                data={
                    "indexes": {
                        "@lastModified": int(time.time()),
                        "@ignoredArticles": "The El La Los Las Le Les",
                        "index": indexes,
                    }
                },
            )
        if name in {"getAlbumList2", "getAlbumList"}:
            albums = _library_albums(service)
            album_type = params.get("type", "newest")
            wishlisted = {
                row["entity_id"]
                for row in service.db.list_library({"wishlisted"})
            }
            if album_type in {"newest", "recent"}:
                albums.sort(
                    key=lambda entity: (
                        _entity_metadata(entity).get("release_date")
                        or entity.get("updated_at")
                        or ""
                    ),
                    reverse=True,
                )
            elif album_type == "alphabeticalByArtist":
                albums.sort(
                    key=lambda entity: (
                        _album_artist_name(_entity_metadata(entity)).casefold(),
                        (_entity_metadata(entity).get("title") or "").casefold(),
                    )
                )
            elif album_type == "alphabeticalByName":
                albums.sort(key=lambda entity: (_entity_metadata(entity).get("title") or "").casefold())
            elif album_type == "starred":
                albums = [album for album in albums if album["id"] in wishlisted]
            elif album_type == "random":
                random.shuffle(albums)
            try:
                size = max(1, min(int(params.get("size", 50)), 500))
                offset = max(0, int(params.get("offset", 0)))
            except ValueError as error:
                raise SubsonicError(0, "Invalid size or offset") from error
            page = albums[offset : offset + size]
            key = "albumList2" if name == "getAlbumList2" else "albumList"
            return _response(
                params,
                data={key: {"album": [_album_obj(album, service=service) for album in page]}},
            )
        if name in {"getStarred2", "getStarred"}:
            starred_albums = [
                album
                for album in _library_albums(service)
                if service.db.get_library_item(album["id"])
                and service.db.get_library_item(album["id"])["state"] == "wishlisted"
            ]
            starred_artists = []
            for row in service.db.list_library({"following"}):
                entity = service.db.get_entity(row["entity_id"])
                if entity:
                    metadata = _entity_metadata(entity)
                    starred_artists.append(
                        {
                            "@id": entity["id"],
                            "@name": metadata.get("name") or entity["id"],
                        }
                    )
            wishlisted_ids = {
                row["entity_id"]
                for row in service.db.list_library({"wishlisted"})
            }
            starred_tracks = [
                song
                for song in _library_tracks(service)
                if song["@id"] in wishlisted_ids or song["@parent"] in wishlisted_ids
            ]
            key = "starred2" if name == "getStarred2" else "starred"
            return _response(
                params,
                data={
                    key: {
                        "artist": starred_artists,
                        "album": [_album_obj(album, service=service) for album in starred_albums],
                        "song": starred_tracks,
                    }
                },
            )
        if name == "getArtist":
            artist_id = params.get("id")
            if not artist_id:
                raise SubsonicError(10, "Required parameter is missing: id")
            if not artist_id.startswith("bc_artist_"):
                artist_id = entity_id("artist", artist_id)
            entity = service.db.get_entity(artist_id)
            if not entity:
                raise SubsonicError(70, "Artist not found")
            albums = [
                album
                for album in _library_albums(service)
                if artist_id
                in (
                    set(_entity_metadata(album).get("performers") or [])
                    | {_album_primary_artist_id(_entity_metadata(album))}
                )
            ]
            metadata = _entity_metadata(entity)
            return _response(
                params,
                data={
                    "artist": {
                        "@id": entity["id"],
                        "@name": metadata.get("name") or entity["id"],
                        "@albumCount": len(albums),
                        "album": [_album_obj(album, service=service) for album in albums],
                    }
                },
            )
        if name == "getAlbum":
            album_id = params.get("id")
            if not album_id:
                raise SubsonicError(10, "Required parameter is missing: id")
            if not album_id.startswith("bc_album_"):
                album_id = entity_id("album", album_id)
            album = service.db.get_entity(album_id)
            if not album or album["type"] != "album":
                raise SubsonicError(70, "Album not found")
            return _response(
                params,
                data={"album": _album_obj(album, service=service, include_songs=True)},
            )
        if name == "getSong":
            song_id = params.get("id")
            if not song_id:
                raise SubsonicError(10, "Required parameter is missing: id")
            if not song_id.startswith("bc_track_"):
                song_id = entity_id("track", song_id)
            entity = service.db.get_entity(song_id)
            if not entity or entity["type"] != "track":
                raise SubsonicError(70, "Song not found")
            return _response(params, data={"song": _song_obj(entity["metadata"])})
        if name == "getMusicDirectory":
            directory_id = params.get("id")
            if not directory_id:
                raise SubsonicError(10, "Required parameter is missing: id")
            artist = service.db.get_entity(directory_id) if directory_id.startswith("bc_artist_") else None
            album = service.db.get_entity(directory_id) if directory_id.startswith("bc_album_") else None
            if artist:
                children = []
                for album in _library_albums(service):
                    metadata = _entity_metadata(album)
                    if directory_id in (
                        set(metadata.get("performers") or [])
                        | {_album_primary_artist_id(metadata)}
                    ):
                        children.append(
                            {
                                **_album_obj(album, service=service),
                                "@isDir": "true",
                            }
                        )
                return _response(
                    params,
                    data={
                        "directory": {
                            "@id": directory_id,
                            "@name": _entity_metadata(artist).get("name") or directory_id,
                            "child": children,
                        }
                    },
                )
            if album:
                metadata = _entity_metadata(album)
                return _response(
                    params,
                    data={
                        "directory": {
                            "@id": directory_id,
                            "@name": metadata.get("title") or directory_id,
                            "child": [
                                _song_obj(track, album=album, album_metadata=metadata)
                                for track in metadata.get("tracks") or []
                                if isinstance(track, dict)
                            ],
                        }
                    },
                )
            raise SubsonicError(70, "Directory not found")
        if name in {"search2", "search3"}:
            query = (params.get("query") or "").strip().casefold()
            artists = [
                artist
                for artist in _library_artists(service)
                if query and query in artist["@name"].casefold()
            ]
            albums = [
                _album_obj(album, service=service)
                for album in _library_albums(service)
                if query and query in (_entity_metadata(album).get("title") or "").casefold()
            ]
            songs = [
                song
                for song in _library_tracks(service)
                if query and query in song["@title"].casefold()
            ]
            try:
                artist_count = max(0, int(params.get("artistCount", 20)))
                album_count = max(0, int(params.get("albumCount", 20)))
                song_count = max(0, int(params.get("songCount", 20)))
            except ValueError as error:
                raise SubsonicError(0, "Invalid search count") from error
            key = "searchResult3" if name == "search3" else "searchResult2"
            return _response(
                params,
                data={
                    key: {
                        "artist": artists[:artist_count],
                        "album": albums[:album_count],
                        "song": songs[:song_count],
                    }
                },
            )
        if name == "getGenres":
            counts: dict[str, dict[str, int]] = {}
            for album in _library_albums(service):
                for tag in _entity_metadata(album).get("tags") or []:
                    counts.setdefault(str(tag), {"songs": 0, "albums": 0})["albums"] += 1
            for song in _library_tracks(service):
                album_id = song.get("@parent")
                album = service.db.get_entity(album_id) if album_id else None
                for tag in _entity_metadata(album).get("tags") or []:
                    counts.setdefault(str(tag), {"songs": 0, "albums": 0})["songs"] += 1
            return _response(
                params,
                data={
                    "genres": {
                        "genre": [
                            {
                                "@value": tag,
                                "@songCount": value["songs"],
                                "@albumCount": value["albums"],
                            }
                            for tag, value in sorted(counts.items())
                        ]
                    }
                },
            )
        if name == "getRandomSongs":
            songs = _library_tracks(service)
            random.shuffle(songs)
            try:
                size = max(1, min(int(params.get("size", 50)), 500))
            except ValueError:
                size = 50
            return _response(params, data={"randomSongs": {"song": songs[:size]}})
        if name == "getCoverArt":
            cover_id = params.get("id")
            if not cover_id:
                raise SubsonicError(10, "Required parameter is missing: id")
            entity = service.db.get_entity(cover_id)
            if not entity and cover_id.startswith("bc_track_"):
                entity = service.db.get_entity(cover_id)
            if not entity:
                raise SubsonicError(70, "Cover art not found")
            metadata = _entity_metadata(entity)
            artwork = metadata.get("artwork_url") or metadata.get("image_url")
            if not artwork:
                raise SubsonicError(70, "Cover art not found")
            return RedirectResponse(artwork, status_code=302)
        if name == "stream":
            return await _stream(params, request)
        if name == "star":
            return await _star(params, request)
        if name == "setRating":
            return await _set_rating(params, request)
        raise SubsonicError(0, f"Unsupported method: {name}")
    except SubsonicError as error:
        return _response(params, error=error)


async def _stream(params: dict[str, str], request: Request) -> Response:
    track_id = params.get("id")
    if not track_id:
        raise SubsonicError(10, "Required parameter is missing: id")
    if not track_id.startswith("bc_track_"):
        track_id = entity_id("track", track_id)
    service = request.app.state.service
    config = request.app.state.config
    entity = service.db.get_entity(track_id)
    if not entity or entity["type"] != "track":
        raise SubsonicError(70, "Track not found")
    artist_id = _track_artist_id(entity)
    if artist_id and artist_id in service.db.blocked_artist_ids():
        raise SubsonicError(50, "Track is blocked")
    metadata = entity["metadata"]
    url = metadata.get("streaming_url")
    updated = parse_datetime(entity.get("updated_at"))
    ttl = config.bandcamp.streaming_url_ttl_seconds
    expired = (
        not updated
        or ttl <= 0
        or (utcnow() - updated).total_seconds() > ttl
    )
    if not url or expired:
        refreshed = await service.bandcamp.resolve_streaming_url(
            int(entity["external_id"])
        )
        if refreshed:
            url = refreshed
            metadata = dict(metadata)
            metadata["streaming_url"] = refreshed
            service.db.upsert_entity(
                entity_id=entity["id"],
                kind="track",
                external_id=entity["external_id"],
                metadata=metadata,
                content_hash=sha256_of(metadata),
                now=utcnow(),
            )
    if not url:
        raise SubsonicError(70, "No stream available")
    if not config.bandcamp.proxy_audio:
        return RedirectResponse(url, status_code=302)
    headers = {}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]
    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
        upstream = await client.get(url, headers=headers)
    response_headers = {}
    for header in ("Content-Range", "Accept-Ranges", "Content-Length"):
        value = upstream.headers.get(header)
        if value is None:
            value = upstream.headers.get(header.lower())
        if value is not None:
            response_headers[header] = value
    response_headers.setdefault("Accept-Ranges", "bytes")
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "audio/mpeg"),
        headers=response_headers,
    )


async def _star(params: dict[str, str], request: Request) -> Response:
    service = request.app.state.service
    if artist_id := params.get("artistId"):
        if not artist_id.startswith("bc_artist_"):
            artist_id = entity_id("artist", artist_id)
        entity = service.db.get_entity(artist_id)
        if not entity:
            raise SubsonicError(70, "Artist not found")
        try:
            await service.bandcamp.follow_band(_entity_external(entity))
        except Exception as error:
            logger.warning("follow_band failed for %s: %r", artist_id, error)
            raise SubsonicError(0, "Could not follow artist on Bandcamp") from error
        service.db.set_library_state(
            artist_id, "following", is_preorder=False, synced_at=utcnow()
        )
        return _response(params, data={})

    album_id = params.get("albumId")
    track_id = params.get("id")
    if album_id:
        if not album_id.startswith("bc_album_"):
            album_id = entity_id("album", album_id)
        album = service.db.get_entity(album_id)
        if not album:
            raise SubsonicError(70, "Album not found")
        try:
            await service.bandcamp.wishlist_item(
                _entity_external(album),
                "a",
                int(
                    (album["metadata"].get("artist") or {}).get("external_id") or 0
                )
                or None,
            )
        except Exception as error:
            logger.warning("wishlist_item failed for %s: %r", album_id, error)
            raise SubsonicError(0, "Could not wishlist album on Bandcamp") from error
        service.db.set_library_state(
            album_id, "wishlisted", is_preorder=False, synced_at=utcnow()
        )
        return _response(params, data={})

    if track_id:
        if not track_id.startswith("bc_track_"):
            track_id = entity_id("track", track_id)
        track = service.db.get_entity(track_id)
        if not track:
            raise SubsonicError(70, "Track not found")
        metadata = track["metadata"]
        album_external = metadata.get("album_external_id")
        band_external = (metadata.get("artist") or {}).get("external_id")
        band_value = int(band_external) if band_external else None

        # Prefer wishlisting the parent album, which is what Bandcamp clients
        # expect. If the album cannot be fetched, fall back to the track itself
        # and keep the local state and upstream write consistent.
        album_stored = None
        if album_external:
            try:
                album = await service.bandcamp.get_album(
                    int(album_external), band_value
                )
                await service._store_album(album)
                album_stored = album
            except Exception as error:
                logger.warning("could not load parent album for %s: %r", track_id, error)

        try:
            if album_stored is not None:
                await service.bandcamp.wishlist_item(
                    album_stored.external_id, "a", band_value
                )
                service.db.set_library_state(
                    album_stored.id,
                    "wishlisted",
                    is_preorder=False,
                    synced_at=utcnow(),
                )
            else:
                await service.bandcamp.wishlist_item(
                    int(track["external_id"]), "t", band_value
                )
                service.db.set_library_state(
                    track_id, "wishlisted", is_preorder=False, synced_at=utcnow()
                )
        except Exception as error:
            logger.warning("wishlist_item failed for %s: %r", track_id, error)
            raise SubsonicError(0, "Could not wishlist track on Bandcamp") from error
        return _response(params, data={})

    raise SubsonicError(10, "Required parameter is missing: id, albumId or artistId")


async def _set_rating(params: dict[str, str], request: Request) -> Response:
    track_id = params.get("id")
    rating = params.get("rating")
    if not track_id or rating is None:
        raise SubsonicError(10, "Required parameters are missing: id, rating")
    if not track_id.startswith("bc_track_"):
        track_id = entity_id("track", track_id)
    service = request.app.state.service
    entity = service.db.get_entity(track_id)
    if not entity:
        raise SubsonicError(70, "Track not found")
    try:
        value = int(rating)
    except ValueError as error:
        raise SubsonicError(0, "rating must be an integer") from error
    artist_id = _track_artist_id(entity)
    if not artist_id:
        raise SubsonicError(70, "Track artist not resolved")
    if value == 1:
        service.block_artist(artist_id, "subsonic:setRating")
    elif value == 0:
        service.unblock_artist(artist_id)
    return _response(params, data={})
