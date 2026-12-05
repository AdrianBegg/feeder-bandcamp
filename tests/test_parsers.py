from __future__ import annotations

import json

from feeder.bandcamp import (
    _format_ticket_price,
    _songkick_event_id,
    _streaming_url,
    extract_artist_links,
    parse_songkick_events,
)


def test_extract_artist_links_normalizes_and_ignores_bandcamp():
    html = """
    <a href="https://instagram.com/alpha">Instagram</a>
    <a href="https://www.youtube.com/@alpha">YouTube</a>
    <a href="https://www.songkick.com/artists/123-alpha?utm=x">Tour</a>
    <a href="https://alpha.example.com">Website</a>
    <a href="https://alphawaves.bandcamp.com/album/x">Album</a>
    <a href="https://twitter.com/alpha">Twitter</a>
    <a href="mailto:hi@example.com">Mail</a>
    """
    links, songkick = extract_artist_links(html)
    assert links["instagram"] == "https://instagram.com/alpha"
    assert links["youtube"] == "https://www.youtube.com/@alpha"
    assert links["website"] == "https://alpha.example.com"
    assert songkick == "https://www.songkick.com/artists/123-alpha"
    assert "twitter.com" not in json.dumps(links)


def test_extract_artist_links_falls_back_to_raw_songkick_url():
    links, songkick = extract_artist_links(
        '<script>var x = "https://www.songkick.com/artists/9-beta";</script>'
    )
    assert songkick == "https://www.songkick.com/artists/9-beta"
    assert links["songkick"] == songkick


def test_parse_songkick_events_from_graph():
    payload = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "MusicEvent",
                "name": "A Show",
                "startDate": "2026-12-12T20:00:00+01:00",
                "url": "https://www.songkick.com/concerts/123456",
                "location": {
                    "name": "Kantine",
                    "address": {
                        "addressLocality": "Berlin",
                        "addressCountry": "Germany",
                    },
                },
                "performer": {"name": "Alpha"},
            }
        ],
    }
    html = (
        '<script type="application/ld+json">'
        + json.dumps(payload)
        + "</script>"
    )
    events = parse_songkick_events(html)
    assert len(events) == 1
    event = events[0]
    assert event.event_id == "123456"
    assert event.city == "Berlin"
    assert event.country == "Germany"
    assert event.venue == "Kantine"
    assert event.artist_name == "Alpha"
    assert event.start_date is not None


def test_parse_songkick_events_ignores_bad_json():
    html = '<script type="application/ld+json">{bad</script>'
    assert parse_songkick_events(html) == []


def test_streaming_url_prefers_mp3_128():
    url, urls = _streaming_url({"flac": "f", "mp3-128": "m"})
    assert url == "m"
    assert urls == {"flac": "f", "mp3-128": "m"}
    assert _streaming_url(None) == (None, {})


def test_songkick_event_id():
    assert _songkick_event_id("https://www.songkick.com/concerts/42") == "42"
    assert _songkick_event_id("urn:event:99999") == "99999"
    assert _songkick_event_id(None) is None


def test_parse_album_uses_nested_band_owner():
    import asyncio

    from feeder.bandcamp import BandcampHTTPGateway

    gateway = BandcampHTTPGateway()
    try:
        album = gateway._parse_album(
            {
                "id": 41,
                "title": "Nested",
                "band": {
                    "band_id": 123,
                    "name": "The Band",
                    "location": "Berlin, Germany",
                },
                "tralbum_artist": "The Band",
                "tracks": [
                    {
                        "track_id": 42,
                        "title": "Track",
                        "band_id": 123,
                        "band_name": "The Band",
                        "duration": 90,
                    }
                ],
            },
            fallback_id=41,
            band_id=None,
        )
    finally:
        asyncio.run(gateway.close())

    assert album.artist.external_id == 123
    assert album.artist.name == "The Band"
    assert album.artist.id == "bc_artist_123"
    assert album.tracks[0].artist.name == "The Band"
    # With the owner name populated, identity resolution does not need a
    # fuzzy name search for an album credited to the page owner.
    assert album.performers() == ["The Band"]

    from feeder.identity import resolve_album_artists

    class Search:
        def __init__(self):
            self.calls = []

        async def search_artist(self, name):
            self.calls.append(name)
            return None

    search = Search()
    resolution = asyncio.run(resolve_album_artists(album, search))
    assert search.calls == []
    assert resolution.ids == ["bc_artist_123"]


def test_format_ticket_price():
    assert _format_ticket_price(25.75, "EUR") == "€25.75"
    assert _format_ticket_price("10", "USD") == "$10.00"
    assert _format_ticket_price(None, "EUR") is None
