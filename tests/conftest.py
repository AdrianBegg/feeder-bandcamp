from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from feeder.config import Config, save_config
from feeder.db import Database
from feeder.fakes import build_demo_gateways
from feeder.main import create_app
from feeder.models import AlbumData, ArtistData, CollectionItem, TrackData
from feeder.service import FeederService


@pytest.fixture
def config(tmp_path):
    return Config.model_validate(
        {
            "database": {"path": str(tmp_path / "feeder.db")},
            "sync": {"scheduler_enabled": False},
            "fake_upstream": True,
            "target_locations": [
                {"tier": "local_city", "city": "Berlin"},
                {"tier": "national", "country": "Germany"},
            ],
            "tag_weights": {"ambient": 2.0, "dub": 1.5},
        }
    )


@pytest.fixture
def db(config):
    database = Database(config.database.path)
    yield database
    database.close()


@pytest.fixture
def gateways():
    return build_demo_gateways()


@pytest.fixture
def service(config, db, gateways):
    bandcamp, songkick = gateways
    return FeederService(db, config, bandcamp, songkick)


@pytest.fixture
def app_client(tmp_path, config, gateways):
    bandcamp, songkick = gateways
    config_path = tmp_path / "config.toml"
    save_config(config, config_path)
    app = create_app(
        config_path=config_path,
        config=config,
        db=Database(config.database.path),
        bandcamp=bandcamp,
        songkick=songkick,
        scheduler_enabled=False,
    )
    with TestClient(app) as client:
        yield client


def make_artist(
    external_id: int,
    name: str,
    *,
    songkick_url: str | None = None,
    links: dict[str, str] | None = None,
    bio: str | None = "bio",
    location: str | None = "Berlin, Germany",
) -> ArtistData:
    return ArtistData(
        external_id=external_id,
        name=name,
        url=f"https://artist{external_id}.bandcamp.com",
        bio=bio,
        location=location,
        external_links=links or {},
        songkick_url=songkick_url,
        tags=["ambient"],
    )


def make_album(
    external_id: int,
    artist: ArtistData,
    *,
    title: str | None = None,
    release_date: datetime | None = None,
    tracks: list[tuple[int, str, str | None]] | None = None,
    tags: list[str] | None = None,
    tralbum_artist: str | None = None,
    is_preorder: bool = False,
) -> AlbumData:
    album = AlbumData(
        external_id=external_id,
        title=title or f"Album {external_id}",
        artist=artist,
        url=f"{artist.url}/album/{external_id}",
        artwork_url=f"https://art.example/{external_id}.jpg",
        release_date=release_date or datetime(2025, 1, 1, tzinfo=timezone.utc),
        tags=tags or ["ambient"],
        tralbum_artist=tralbum_artist,
        is_preorder=is_preorder,
    )
    for number, (track_id, track_title, streaming) in enumerate(tracks or [], 1):
        album.tracks.append(
            TrackData(
                external_id=track_id,
                title=track_title,
                artist=artist,
                album_id=external_id,
                album_title=album.title,
                url=f"{album.url}#t{number}",
                duration=120.0 + number,
                track_number=number,
                streaming_url=streaming,
                streaming_urls={"mp3-128": streaming} if streaming else {},
                artwork_url=album.artwork_url,
                tags=album.tags,
                tralbum_artist=tralbum_artist,
            )
        )
    return album


def collection_item(album: AlbumData, *, state: str = "collected") -> CollectionItem:
    return CollectionItem(
        item_type="album",
        item_id=album.external_id,
        band_id=album.artist.external_id,
        tralbum_id=album.external_id,
        tralbum_type="a",
        band_name=album.artist.name,
        title=album.title,
        url=album.url,
        is_preorder=album.is_preorder,
    )
