from __future__ import annotations

import hashlib

import httpx
import pytest

from feeder.bandcamp import BandcampError


def sync_all(client):
    response = client.post("/api/v1/sync/all")
    assert response.status_code == 200, response.text
    return response.json()


def test_console_and_health(app_client):
    health = app_client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    console = app_client.get("/")
    assert console.status_code == 200
    assert "Bandcamp Feeder" in console.text
    assert app_client.get("/static/app.js").status_code == 200


def test_feed_pagination_and_validation(app_client):
    sync_all(app_client)
    response = app_client.get("/api/v1/feeds/music.released?after_seq=0&limit=1")
    assert response.status_code == 200
    body = response.json()
    assert body["feed_name"] == "music.released"
    assert body["next_after_seq"] >= 1
    assert len(body["events"]) <= 1
    assert app_client.get("/api/v1/feeds/nope").status_code == 404
    assert app_client.get("/api/v1/feeds/music.released?limit=501").status_code == 422
    assert app_client.get("/api/v1/feeds/music.released?after_seq=-1").status_code == 422


def test_config_read_and_update_masks_secrets(app_client, tmp_path):
    config = app_client.get("/api/v1/config").json()
    assert config["bandcamp"]["identity_token"] == "********"
    assert config["subsonic"]["password"] == "********"
    config["mixtape"]["batch_size"] = 7
    response = app_client.put("/api/v1/config", json=config)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["mixtape"]["batch_size"] == 7
    assert saved["bandcamp"]["identity_token"] == "********"
    assert app_client.get("/api/v1/config").json()["mixtape"]["batch_size"] == 7
    # Invalid values are rejected without changing the running config.
    bad = app_client.put("/api/v1/config", json={"mixtape": {"batch_size": 0}})
    assert bad.status_code == 422
    assert app_client.get("/api/v1/config").json()["mixtape"]["batch_size"] == 7


def test_blocklist_endpoints(app_client):
    sync_all(app_client)
    before = app_client.get("/api/v1/status").json()["seed_artists"]
    response = app_client.post("/api/v1/blocklist/artists/101", json={"reason": "test"})
    assert response.status_code == 200
    assert response.json()["artist_id"] == "bc_artist_101"
    after = app_client.get("/api/v1/status").json()["seed_artists"]
    assert after == before - 1
    listing = app_client.get("/api/v1/blocklist").json()
    blocked = next(row for row in listing["artists"] if row["entity_id"] == "bc_artist_101")
    assert blocked["name"] == "Alpha Waves"
    app_client.delete("/api/v1/blocklist/artists/101")
    assert app_client.get("/api/v1/status").json()["seed_artists"] == before

    app_client.post("/api/v1/blocklist/fans/501", json={"reason": "noise"})
    fans = app_client.get("/api/v1/blocklist").json()["fans"]
    assert fans[0]["fan_id"] == "501"
    app_client.delete("/api/v1/blocklist/fans/501")
    assert app_client.get("/api/v1/blocklist").json()["fans"] == []


def test_status_and_events(app_client):
    sync_all(app_client)
    status = app_client.get("/api/v1/status").json()
    assert status["entities"]["artist"] == 3
    assert status["scheduler"] is None
    events = app_client.get("/api/v1/events?limit=5").json()
    assert len(events["events"]) == 5
    assert events["events"][0]["seq_id"] < events["events"][-1]["seq_id"]


def test_manual_sync_jobs(app_client):
    for job in ("library", "fan_feed", "preorders", "songkick", "mixtape", "all"):
        response = app_client.post(f"/api/v1/sync/{job}")
        assert response.status_code == 200, (job, response.text)
    assert app_client.post("/api/v1/sync/nope").status_code == 404


def test_subsonic_auth_and_playlist(app_client):
    sync_all(app_client)
    token = hashlib.md5(b"change-mesalt").hexdigest()
    ok = app_client.get(
        f"/rest/ping.view?u=feeder&t={token}&s=salt&f=json"
    ).json()
    assert ok["subsonic-response"]["status"] == "ok"
    assert ok["subsonic-response"]["openSubsonic"] is True

    wrong = app_client.get("/rest/ping.view?u=feeder&p=nope&f=json").json()
    assert wrong["subsonic-response"]["status"] == "failed"
    assert wrong["subsonic-response"]["error"]["code"] == 40
    missing = app_client.get("/rest/ping.view?f=json").json()
    assert missing["subsonic-response"]["error"]["code"] == 10

    xml = app_client.get("/rest/ping.view?u=feeder&p=change-me&f=xml")
    assert xml.status_code == 200
    assert 'openSubsonic="true"' in xml.text
    assert "<subsonic-response" in xml.text

    playlists = app_client.get(
        "/rest/getPlaylists.view?u=feeder&p=change-me&f=json"
    ).json()["subsonic-response"]
    assert playlists["playlists"]["playlist"][0]["id"] == "mixtape-feed"
    assert playlists["playlists"]["playlist"][0]["songCount"] >= 1

    playlist = app_client.get(
        "/rest/getPlaylist.view?u=feeder&p=change-me&f=json&id=mixtape-feed"
    ).json()["subsonic-response"]["playlist"]
    assert playlist["id"] == "mixtape-feed"
    assert playlist["entry"][0]["id"].startswith("bc_track_")
    assert "coverArt" in playlist["entry"][0]

    playlist_xml = app_client.get(
        "/rest/getPlaylist.view?u=feeder&p=change-me&f=xml&id=mixtape-feed"
    ).text
    assert '<playlist id="mixtape-feed"' in playlist_xml
    assert "<entry " in playlist_xml
    assert 'title="' in playlist_xml


def test_subsonic_license_and_errors(app_client):
    license_response = app_client.get(
        "/rest/getLicense.view?u=feeder&p=change-me&f=json"
    ).json()["subsonic-response"]
    assert license_response["license"]["valid"] is True
    license_xml = app_client.get(
        "/rest/getLicense.view?u=feeder&p=change-me&f=xml"
    ).text
    assert '<license valid="true" email=""' in license_xml
    missing = app_client.get(
        "/rest/getPlaylist.view?u=feeder&p=change-me&f=json&id=nope"
    ).json()["subsonic-response"]
    assert missing["error"]["code"] == 70
    unsupported = app_client.get(
        "/rest/nope.view?u=feeder&p=change-me&f=json"
    ).json()["subsonic-response"]
    assert unsupported["status"] == "failed"


def test_subsonic_stream_redirect_and_block_eviction(app_client):
    sync_all(app_client)
    entries = app_client.get(
        "/rest/getPlaylist.view?u=feeder&p=change-me&f=json&id=mixtape-feed"
    ).json()["subsonic-response"]["playlist"]["entry"]
    assert entries
    track_id = entries[0]["id"]
    stream = app_client.get(
        f"/rest/stream.view?u=feeder&p=change-me&f=json&id={track_id}",
        follow_redirects=False,
    )
    assert stream.status_code == 302
    assert stream.headers["location"].startswith("https://")

    block = app_client.get(
        f"/rest/setRating.view?u=feeder&p=change-me&f=json&id={track_id}&rating=1"
    ).json()["subsonic-response"]
    assert block["status"] == "ok"
    after = app_client.get(
        "/rest/getPlaylist.view?u=feeder&p=change-me&f=json&id=mixtape-feed"
    ).json()["subsonic-response"]["playlist"]["entry"]
    assert track_id not in {entry["id"] for entry in after}
    blocked_stream = app_client.get(
        f"/rest/stream.view?u=feeder&p=change-me&f=json&id={track_id}"
    ).json()["subsonic-response"]
    assert blocked_stream["error"]["code"] == 50


def test_subsonic_star_writes_upstream(app_client, gateways):
    sync_all(app_client)
    bandcamp, _ = gateways
    response = app_client.get(
        "/rest/star.view?u=feeder&p=change-me&f=json&artistId=bc_artist_103"
    ).json()["subsonic-response"]
    assert response["status"] == "ok"
    assert ("follow_band", 103) in bandcamp.writes

    response = app_client.get(
        "/rest/star.view?u=feeder&p=change-me&f=json&albumId=bc_album_204"
    ).json()["subsonic-response"]
    assert response["status"] == "ok"
    assert any(call[0] == "wishlist_item" and call[1][0] == 204 for call in bandcamp.writes)


def test_subsonic_stream_proxy_mode(app_client, monkeypatch):
    sync_all(app_client)
    entries = app_client.get(
        "/rest/getPlaylist.view?u=feeder&p=change-me&f=json&id=mixtape-feed"
    ).json()["subsonic-response"]["playlist"]["entry"]
    track_id = entries[0]["id"]
    seen: dict[str, object] = {}

    class FakeResponse:
        status_code = 206
        content = b"audio-bytes"
        headers = {
            "content-type": "audio/mpeg",
            "content-range": "bytes 0-10/11",
            "accept-ranges": "bytes",
            "content-length": "11",
        }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            seen["url"] = url
            seen["headers"] = headers or {}
            return FakeResponse()

    monkeypatch.setattr("feeder.api.subsonic.httpx.AsyncClient", FakeClient)
    app_client.app.state.config.bandcamp.proxy_audio = True

    response = app_client.get(
        f"/rest/stream.view?u=feeder&p=change-me&f=json&id={track_id}",
        headers={"Range": "bytes=0-10"},
    )
    assert response.status_code == 206
    assert response.content == b"audio-bytes"
    assert seen["headers"]["Range"] == "bytes=0-10"
    assert seen["url"].startswith("https://")
    assert response.headers["content-range"] == "bytes 0-10/11"
    assert response.headers["accept-ranges"] == "bytes"


def test_sync_upstream_errors_are_http_errors(app_client):
    async def missing_token():
        raise BandcampError("BANDCAMP_IDENTITY_TOKEN is required")

    app_client.app.state.service.bandcamp.get_collection = missing_token
    response = app_client.post("/api/v1/sync/library")
    assert response.status_code == 400
    assert "identity token" in response.json()["detail"].lower().replace("_", " ")
    assert app_client.post("/api/v1/sync/all").status_code == 400

    async def upstream_failure():
        raise BandcampError("unexpected JSON shape from Bandcamp")

    app_client.app.state.service.bandcamp.get_collection = upstream_failure
    assert app_client.post("/api/v1/sync/library").status_code == 502

    async def network_failure():
        raise httpx.ConnectError("no route to host")

    app_client.app.state.service.bandcamp.get_collection = network_failure
    response = app_client.post("/api/v1/sync/library")
    assert response.status_code == 502
    assert "upstream request failed" in response.json()["detail"].lower()


def test_logs_endpoint_tail_and_cursor(app_client, tmp_path):
    log_path = tmp_path / "console.log"
    log_path.write_text("one\ntwo\nthree\n", encoding="utf-8")
    app_client.app.state.log_path = str(log_path)

    first = app_client.get("/api/v1/logs?tail=2")
    assert first.status_code == 200
    body = first.json()
    assert body["exists"] is True
    assert body["reset"] is True
    assert body["lines"] == ["two", "three"]
    cursor = body["cursor"]

    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("four\n")

    second = app_client.get(f"/api/v1/logs?after={cursor}")
    assert second.status_code == 200
    body = second.json()
    assert body["reset"] is False
    assert body["lines"] == ["four"]
    assert body["cursor"] > cursor

    rewind = app_client.get("/api/v1/logs?after=999999&tail=1")
    assert rewind.json()["reset"] is True
    assert rewind.json()["lines"] == ["four"]


def test_control_endpoints(app_client):
    assert app_client.post("/api/v1/control/restart").status_code == 501
    called: list[bool] = []
    app_client.app.state.restart_callback = lambda: called.append(True)
    response = app_client.post("/api/v1/control/restart")
    assert response.status_code == 200
    assert called == [True]

    # The test app is created with the scheduler disabled.
    assert app_client.post("/api/v1/control/scheduler/restart").status_code == 409


def test_subsonic_library_endpoints(app_client):
    sync_all(app_client)
    base = "/rest/{}.view?u=feeder&p=change-me&f=json"
    scan = app_client.get(base.format("getScanStatus")).json()["subsonic-response"]
    assert scan["scanStatus"]["scanning"] is False
    user = app_client.get(base.format("getUser")).json()["subsonic-response"]
    assert user["user"]["username"] == "feeder"
    artists = app_client.get(base.format("getArtists")).json()["subsonic-response"]
    assert artists["artists"]["index"]
    album_list = app_client.get(base.format("getAlbumList2") + "&type=newest").json()[
        "subsonic-response"
    ]
    assert album_list["albumList2"]["album"]
    album_id = album_list["albumList2"]["album"][0]["id"]
    album = app_client.get(base.format("getAlbum") + f"&id={album_id}").json()[
        "subsonic-response"
    ]
    assert album["album"]["song"]
    artist_id = album["album"]["parent"]
    artist = app_client.get(base.format("getArtist") + f"&id={artist_id}").json()[
        "subsonic-response"
    ]
    assert artist["artist"]["album"]
    directory = app_client.get(base.format("getMusicDirectory") + f"&id={album_id}").json()[
        "subsonic-response"
    ]
    assert directory["directory"]["child"]
    genres = app_client.get(base.format("getGenres")).json()["subsonic-response"]
    assert "genres" in genres
    search = app_client.get(base.format("search3") + "&query=Alpha").json()[
        "subsonic-response"
    ]
    assert "searchResult3" in search
