from __future__ import annotations

import pytest

from feeder.identity import resolve_album_artists
from feeder.models import AlbumData, ArtistData, TrackData


class Search:
    def __init__(self, artists: dict[str, ArtistData]):
        self.artists = {name.casefold(): artist for name, artist in artists.items()}

    async def search_artist(self, name: str) -> ArtistData | None:
        return self.artists.get(name.casefold())


def owner() -> ArtistData:
    return ArtistData(external_id=1, name="Label Records", url="https://label.bandcamp.com")


def album(tralbum_artist=None, track_credits=()):
    value = AlbumData(external_id=10, title="Release", artist=owner())
    value.tralbum_artist = tralbum_artist
    for index, credit in enumerate(track_credits, 1):
        value.tracks.append(
            TrackData(
                external_id=index,
                title=f"Track {index}",
                artist=owner(),
                tralbum_artist=credit,
            )
        )
    return value


@pytest.mark.asyncio
async def test_owner_is_used_when_no_explicit_credit():
    result = await resolve_album_artists(album(), Search({}))
    assert result.ids == ["bc_artist_1"]
    assert not result.excluded


@pytest.mark.asyncio
async def test_explicit_performer_wins_over_label():
    performer = ArtistData(external_id=2, name="The Performer")
    result = await resolve_album_artists(
        album(tralbum_artist="The Performer"), Search({"The Performer": performer})
    )
    assert result.ids == ["bc_artist_2"]


@pytest.mark.asyncio
async def test_credit_equal_to_owner_collapses_to_owner():
    result = await resolve_album_artists(
        album(tralbum_artist="Label Records"), Search({})
    )
    assert result.ids == ["bc_artist_1"]


@pytest.mark.asyncio
async def test_various_artists_is_compilation():
    result = await resolve_album_artists(
        album(tralbum_artist="Various Artists"), Search({})
    )
    assert result.compilation
    assert result.excluded
    assert result.ids == []


@pytest.mark.asyncio
async def test_more_than_three_distinct_performers_is_compilation():
    result = await resolve_album_artists(
        album(track_credits=["A", "B", "C", "D"]), Search({})
    )
    assert result.compilation


@pytest.mark.asyncio
async def test_three_distinct_performers_are_kept():
    artists = {
        name: ArtistData(external_id=index, name=name)
        for index, name in enumerate(["A", "B", "C"], 10)
    }
    result = await resolve_album_artists(
        album(track_credits=["A", "B", "C"]), Search(artists)
    )
    assert not result.compilation
    assert set(result.ids) == {"bc_artist_10", "bc_artist_11", "bc_artist_12"}


@pytest.mark.asyncio
async def test_owner_and_explicit_performer_are_both_kept():
    performer = ArtistData(external_id=2, name="Guest")
    result = await resolve_album_artists(
        album(track_credits=["Label Records", "Guest"]),
        Search({"Guest": performer}),
    )
    assert set(result.ids) == {"bc_artist_1", "bc_artist_2"}


@pytest.mark.asyncio
async def test_unknown_performer_falls_back_to_owner():
    result = await resolve_album_artists(
        album(tralbum_artist="Unknown Person"), Search({})
    )
    assert result.ids == ["bc_artist_1"]
    assert result.unresolved_performers == ["Unknown Person"]
