"""Performer-vs-label identity resolution.

Bandcamp pages are owned by a "band" (often a label). The explicit
`tralbum_artist` credit is the performer. This module applies the precedence
rules from the intent and rejects compilations before they pollute the seed
artist graph.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from .models import AlbumData, ArtistData


class ArtistSearch(Protocol):
    async def search_artist(self, name: str) -> ArtistData | None: ...


@dataclass(slots=True)
class Resolution:
    artists: list[ArtistData] = field(default_factory=list)
    compilation: bool = False
    unresolved_performers: list[str] = field(default_factory=list)

    @property
    def excluded(self) -> bool:
        return self.compilation or not self.artists

    @property
    def ids(self) -> list[str]:
        return [artist.id for artist in self.artists]


def _same_name(left: str | None, right: str | None) -> bool:
    return (left or "").strip().casefold() == (right or "").strip().casefold()


def is_compilation(album: AlbumData) -> bool:
    performers = album.performers()
    if any(_same_name(value, "Various Artists") for value in performers):
        return True
    return len({value.casefold() for value in performers}) > 3


async def resolve_album_artists(
    album: AlbumData,
    search: ArtistSearch,
    *,
    max_distinct_performers: int = 3,
) -> Resolution:
    """Resolve every performer on a release to a canonical artist.

    The owner is always considered first. Explicit performer credits that are
    empty or equal to the owner's display name collapse to the owner. Other
    credits are looked up by exact name; unknown credits are reported and do
    not become seed artists.
    """
    performers = album.performers()
    distinct = {value.casefold() for value in performers}
    if any(_same_name(value, "Various Artists") for value in performers):
        return Resolution(compilation=True)
    if len(distinct) > max_distinct_performers:
        return Resolution(compilation=True)

    owner = album.artist
    resolved: dict[str, ArtistData] = {}
    unresolved: list[str] = []
    owner_credited = False
    for performer in performers:
        if _same_name(performer, owner.name):
            owner_credited = True
            continue
        found = await search.search_artist(performer)
        if found is None:
            unresolved.append(performer)
            continue
        resolved.setdefault(found.id, found)

    # An explicit, different performer owns the attribution. The page owner is
    # only included when a track actually credits the owner as well, or when no
    # explicit performer could be resolved.
    if owner_credited:
        resolved[owner.id] = owner
    if not resolved:
        resolved[owner.id] = owner

    return Resolution(
        artists=list(resolved.values()),
        unresolved_performers=unresolved,
    )
