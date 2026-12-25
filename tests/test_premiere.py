"""
Tests for mirroring Yandex's weekly "Премьера" playlist into Spotify.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from store import PREMIERE, STATUS_ERROR, STATUS_NOT_FOUND, SyncStore  # noqa: E402
from test_sync import FakeSpotify, FakeYandex, FakeYandexTrack, sp_track  # noqa: E402


@pytest.fixture(autouse=True)
def no_delays_or_overrides(monkeypatch):
    monkeypatch.setattr(main, "YANDEX_REQUEST_DELAY", 0)
    monkeypatch.setattr(main, "SPOTIFY_REQUEST_DELAY", 0)
    monkeypatch.setattr(main, "PREMIERE_PLAYLIST_ID", "")


@pytest.fixture()
def store(tmp_path):
    with SyncStore(str(tmp_path / "sync.db")) as s:
        yield s


def generated(track_ids, track_count=None, type_="recentTracks"):
    """A generated playlist as the API returns it, keys already snake_cased."""
    return {
        "type": type_, "ready": True,
        "data": {
            "owner": {"uid": 503646255}, "kind": 1000, "title": "Премьера",
            "track_count": len(track_ids) if track_count is None else track_count,
            "tracks": [{"id": i} for i in track_ids],
        },
    }


class PremiereYandex(FakeYandex):
    base_url = "https://yandex.test"

    def __init__(self, catalogue, edition, direct_error=None, feed_items=(), full=()):
        super().__init__(catalogue=catalogue)
        self.edition = edition
        self.direct_error = direct_error
        self.feed_items = list(feed_items)
        self.full = full
        self.request = self

    def get(self, url):
        path = url.removeprefix("https://yandex.test/")
        if path == "playlists/personal/recentTracks":
            if self.direct_error:
                raise self.direct_error
            return self.edition
        if path == "feed":
            return {"generated_playlists": self.feed_items}
        assert path == "users/503646255/playlists/1000"
        return generated(self.full)["data"]


class PremiereSpotify(FakeSpotify):
    def __init__(self, *args, write_error=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.write_error = write_error
        self.created: list[dict] = []
        self.playlists: dict[str, list[str]] = {}
        self.descriptions: dict[str, str] = {}
        self.writes = 0

    def _post(self, url, payload=None):
        if url == "me/playlists":
            self.created.append(payload)
            playlist_id = f"pl{len(self.created)}"
            self.playlists[playlist_id] = []
            return {"id": playlist_id}
        self._write(url, payload, append=True)

    def _put(self, url, payload=None):
        if url.endswith("/items"):
            self._write(url, payload, append=False)
        else:
            self.descriptions[url.split("/")[1]] = payload["description"]

    def _write(self, url, payload, append):
        if self.write_error:
            raise self.write_error
        assert len(payload["uris"]) <= 100
        self.writes += 1
        playlist_id = url.split("/")[1]
        kept = self.playlists.get(playlist_id, []) if append else []
        self.playlists[playlist_id] = kept + payload["uris"]


def catalogues(n, prefix="Song"):
    """The same n tracks as they appear on Yandex (ya0…) and Spotify (sp0…)."""
    names = [f"{prefix}{i}" for i in range(n)]
    return (
        [FakeYandexTrack(f"ya{i}", [f"Artist{i}"], name) for i, name in enumerate(names)],
        [sp_track(f"sp{i}", [f"Artist{i}"], name) for i, name in enumerate(names)],
    )


def uris(*numbers):
    return [f"spotify:track:sp{i}" for i in numbers]


class TestMirroring:
    def test_creates_a_private_playlist_in_yandex_order(self, store):
        ya_tracks, sp_tracks = catalogues(3)
        sp = PremiereSpotify(catalogue=sp_tracks)

        main.sync_premiere(sp, PremiereYandex(ya_tracks, generated(["ya2", "ya0", "ya1"])), store)

        assert sp.playlists == {"pl1": uris(2, 0, 1)}
        assert sp.created[0]["name"] == "Премьера"
        assert sp.created[0]["public"] is False
        assert "найдено 3 из 3" in sp.descriptions["pl1"]

    def test_new_edition_replaces_the_same_playlist(self, store):
        ya_tracks, sp_tracks = catalogues(4)
        sp = PremiereSpotify(catalogue=sp_tracks)
        ya = PremiereYandex(ya_tracks, generated(["ya0", "ya1"]))
        main.sync_premiere(sp, ya, store)

        ya.edition = generated(["ya2", "ya3"])
        main.sync_premiere(sp, ya, store)

        assert sp.playlists == {"pl1": uris(2, 3)}

    def test_unchanged_edition_costs_spotify_nothing(self, store):
        ya_tracks, sp_tracks = catalogues(2)
        sp = PremiereSpotify(catalogue=sp_tracks)
        ya = PremiereYandex(ya_tracks, generated(["ya0", "ya1"]))
        main.sync_premiere(sp, ya, store)
        writes, searches = sp.writes, len(sp.search_calls)

        main.sync_premiere(sp, ya, store)

        assert (sp.writes, len(sp.search_calls)) == (writes, searches)

    def test_more_than_one_batch_is_appended(self, store):
        ya_tracks, sp_tracks = catalogues(130)
        sp = PremiereSpotify(catalogue=sp_tracks)

        main.sync_premiere(
            sp, PremiereYandex(ya_tracks, generated([t.id for t in ya_tracks])), store)

        assert sp.playlists["pl1"] == uris(*range(130))

    def test_likes_are_left_alone(self, store):
        ya_tracks, sp_tracks = catalogues(2)
        sp = PremiereSpotify(catalogue=sp_tracks)

        main.sync_premiere(sp, PremiereYandex(ya_tracks, generated(["ya0", "ya1"])), store)

        assert sp.added == []
        assert store.should_attempt(main.YA_TO_SP, "ya0") is True

    def test_configured_playlist_is_used(self, store, monkeypatch):
        monkeypatch.setattr(main, "PREMIERE_PLAYLIST_ID", "mine")
        ya_tracks, sp_tracks = catalogues(1)
        sp = PremiereSpotify(catalogue=sp_tracks)

        main.sync_premiere(sp, PremiereYandex(ya_tracks, generated(["ya0"])), store)

        assert sp.created == []
        assert sp.playlists == {"mine": uris(0)}


class TestLateReleases:
    def test_track_that_appears_on_spotify_later_is_added(self, store):
        ya_tracks, sp_tracks = catalogues(3)
        sp = PremiereSpotify(catalogue=sp_tracks[:2])
        ya = PremiereYandex(ya_tracks, generated(["ya0", "ya1", "ya2"]))
        main.sync_premiere(sp, ya, store)
        assert sp.playlists["pl1"] == uris(0, 1)
        assert store.get(PREMIERE, "ya2")["status"] == STATUS_NOT_FOUND

        sp.catalogue = sp_tracks
        main.sync_premiere(sp, ya, store)
        assert sp.playlists["pl1"] == uris(0, 1), "must wait before searching again"

        store._db.execute("UPDATE sync_state SET last_attempt = '2020-01-01T00:00:00+00:00'")
        main.sync_premiere(sp, ya, store)
        assert sp.playlists["pl1"] == uris(0, 1, 2)


class TestFailures:
    def test_spotify_outage_keeps_last_weeks_playlist(self, store):
        ya_tracks, sp_tracks = catalogues(5)
        sp = PremiereSpotify(catalogue=sp_tracks)
        ya = PremiereYandex(ya_tracks, generated(["ya0", "ya1"]))
        main.sync_premiere(sp, ya, store)

        # One track carries over, so there is a match even though search is down.
        ya.edition = generated(["ya1", "ya2", "ya3", "ya4"])
        sp.search_error = RuntimeError("503")
        main.sync_premiere(sp, ya, store)
        assert sp.playlists["pl1"] == uris(0, 1)
        assert store.get(PREMIERE, "ya2")["status"] == STATUS_ERROR

        sp.search_error = None
        main.sync_premiere(sp, ya, store)
        assert sp.playlists["pl1"] == uris(1, 2, 3, 4)

    def test_empty_edition_keeps_the_playlist(self, store):
        ya_tracks, sp_tracks = catalogues(1)
        sp = PremiereSpotify(catalogue=sp_tracks)
        ya = PremiereYandex(ya_tracks, generated(["ya0"]))
        main.sync_premiere(sp, ya, store)

        ya.edition = generated([])
        main.sync_premiere(sp, ya, store)

        assert sp.playlists["pl1"] == uris(0)

    def test_failed_write_is_retried_without_a_second_playlist(self, store):
        ya_tracks, sp_tracks = catalogues(2)
        sp = PremiereSpotify(catalogue=sp_tracks, write_error=RuntimeError("502"))
        ya = PremiereYandex(ya_tracks, generated(["ya0", "ya1"]))
        main.sync_premiere(sp, ya, store)

        sp.write_error = None
        main.sync_premiere(sp, ya, store)

        assert len(sp.created) == 1
        assert sp.playlists == {"pl1": uris(0, 1)}

    def test_yandex_failure_does_not_raise(self, store, caplog):
        sp = PremiereSpotify()
        ya = PremiereYandex([], None, direct_error=RuntimeError("404"),
                            feed_items=[generated(["ya0"], type_="neverHeard")])

        main.sync_premiere(sp, ya, store)

        assert sp.created == []
        assert "available: neverHeard" in caplog.text


class TestFetchingTheEdition:
    def test_falls_back_to_the_feed(self):
        ya = PremiereYandex([], None, direct_error=RuntimeError("404"), feed_items=[
            generated(["x"], type_="playlistOfTheDay"), generated(["ya0", "ya1"]),
        ])
        assert main.get_premiere_track_ids(ya) == ["ya0", "ya1"]

    def test_preview_is_expanded_to_the_full_list(self):
        ya = PremiereYandex([], generated(["1", "2"], track_count=4),
                            full=["1", "2", "3:77", "4"])
        assert main.get_premiere_track_ids(ya) == ["1", "2", "3", "4"]
