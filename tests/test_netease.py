"""NetEase client / export behaviour against recorded payload shapes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from n2s.config import Paths, read_json
from n2s.netease.auth import AuthError, parse_cookie_header
from n2s.netease.client import ApiError, NeteaseClient, Playlist, Track
from n2s.netease.export import export_all, iter_exported, load_tracks


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeSession:
    """Maps (path, params) to canned payloads and records the calls."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, timeout=None):
        path = url.split("music.163.com", 1)[-1]
        self.calls.append((path, params or {}))
        for key, payload in self.routes.items():
            if path == key:
                return FakeResponse(payload)
        raise AssertionError(f"unexpected request {path} {params}")


# --------------------------------------------------------------------------- #
# cookies
# --------------------------------------------------------------------------- #
def test_parse_cookie_header_keeps_pairs():
    jar = parse_cookie_header("MUSIC_U=abc; __csrf=def; os=pc")
    assert jar == {"MUSIC_U": "abc", "__csrf": "def", "os": "pc"}


def test_parse_cookie_header_tolerates_newlines():
    jar = parse_cookie_header("MUSIC_U=abc\nos=pc")
    assert jar["MUSIC_U"] == "abc"


def test_parse_cookie_header_requires_music_u():
    with pytest.raises(AuthError):
        parse_cookie_header("__csrf=def")


# --------------------------------------------------------------------------- #
# track normalisation
# --------------------------------------------------------------------------- #
def test_track_key_is_case_insensitive():
    a = Track(name="Song", artist="Artist")
    b = Track(name=" song ", artist="ARTIST")
    assert a.key() == b.key()


def test_track_roundtrip():
    t = Track(name="n", artist="a", album="al", duration=123, song_id=9)
    assert Track.from_dict(t.to_dict()) == t


def test_client_parses_artists_and_duration():
    song = {"id": 7, "name": "Numb", "artists": [{"name": "Linkin Park"}],
            "album": {"name": "Meteora"}, "duration": 185_000}
    track = NeteaseClient._to_track(song)
    assert track == Track(name="Numb", artist="Linkin Park", album="Meteora",
                          duration=185, song_id=7)


def test_client_parses_ar_al_shape():
    song = {"id": 8, "name": "x", "ar": [{"name": "A"}, {"name": "B"}],
            "al": {"name": "alb"}, "dt": 61_000}
    track = NeteaseClient._to_track(song)
    assert track.artist == "A, B"
    assert track.duration == 61


def test_client_rejects_song_without_id():
    assert NeteaseClient._to_track({"name": "nope"}) is None


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #
def build_client():
    session = FakeSession({
        "/api/user/playlist": {"code": 200, "playlist": [
            {"id": 1, "name": "Mix/A", "trackCount": 3, "specialType": 0,
             "creator": {"userId": 42}},
            {"id": 2, "name": "Liked", "trackCount": 2, "specialType": 5,
             "creator": {"userId": 42}},
        ]},
        "/api/v6/playlist/detail": {"code": 200, "playlist": {
            "trackIds": [{"id": 10}, {"id": 11}, {"id": 10}]}},
        "/api/song/detail": {"code": 200, "songs": [
            {"id": 10, "name": "One", "artists": [{"name": "A"}], "duration": 60_000},
            {"id": 11, "name": "Two", "artists": [{"name": "B"}], "duration": 90_000},
        ]},
        "/api/nuser/account/get": {"code": 200, "account": {"id": 42},
                                   "profile": {"nickname": "tester"}},
    })
    return NeteaseClient(session)


def test_account_and_playlists():
    client = build_client()
    uid, nickname = client.account()
    assert (uid, nickname) == (42, "tester")
    playlists = client.playlists(uid)
    assert [p.name for p in playlists] == ["Mix/A", "Liked"]
    assert playlists[1].is_liked


def test_playlist_tracks_dedupes():
    tracks = build_client().playlist_tracks(1)
    assert [t.name for t in tracks] == ["One", "Two"]


def test_export_all_writes_files(tmp_path):
    paths = Paths(tmp_path)
    entries = export_all(build_client(), 42, paths)
    assert len(entries) == 2
    assert read_json(paths.export_index)[0]["count"] == 2
    # '/' in the playlist name must not create a nested path
    written = list(paths.export_dir.glob("*.json"))
    assert len(written) == 2
    assert all(f.parent == paths.export_dir for f in written)


def test_export_skips_liked_when_asked(tmp_path):
    paths = Paths(tmp_path)
    entries = export_all(build_client(), 42, paths, include_liked=False)
    assert [e.name for e in entries] == ["Mix/A"]


def test_load_tracks_dedupes_across_playlists(tmp_path):
    paths = Paths(tmp_path)
    export_all(build_client(), 42, paths)
    tracks = load_tracks(paths)
    assert len(tracks) == 2
    assert {t.name for t in tracks} == {"One", "Two"}


def test_iter_exported_skips_missing_files(tmp_path):
    paths = Paths(tmp_path)
    export_all(build_client(), 42, paths)
    first = Path(read_json(paths.export_index)[0]["file"])
    first.unlink()
    assert len(iter_exported(paths)) == 1


# --------------------------------------------------------------------------- #
# rate limits and retry passes
# --------------------------------------------------------------------------- #
class FlakyClient(NeteaseClient):
    """Fails the first N playlist fetches the way NetEase throttles do."""

    def __init__(self, session, *, fail_times: int, code: int = 406):
        super().__init__(session, retries=1, backoff=0.0, rate_limit_sleep=0.0)
        self.song_pause = 0.0
        self.fail_times = fail_times
        self.code = code
        self.calls = 0

    def playlist_tracks(self, playlist_id, dedupe=True):  # noqa: ARG002
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ApiError(f"playlist {playlist_id} rate limited (code {self.code})")
        return [Track(name="One", artist="A", duration=60)]


def test_export_retries_throttled_playlists(tmp_path):
    paths = Paths(tmp_path)
    client = FlakyClient(build_client().session, fail_times=1)
    entries = export_all(client, 42, paths, retry_passes=2, retry_delay=0.0)
    assert all(e.file for e in entries), "a throttled playlist must be retried"


def test_export_keeps_previous_file_when_retries_run_out(tmp_path):
    paths = Paths(tmp_path)
    good = FlakyClient(build_client().session, fail_times=0)
    export_all(good, 42, paths, retry_passes=0)
    before = read_json(paths.export_index)

    broken = FlakyClient(build_client().session, fail_times=99)
    entries = export_all(broken, 42, paths, retry_passes=1, retry_delay=0.0)
    assert [e.count for e in entries] == [e["count"] for e in before]
    assert len(list(paths.export_dir.glob("*.json"))) == 2


def test_client_retries_rate_limit_code():
    """405 and 406 are both "operation too frequent" and must back off, not fail."""
    class OnceSession:
        def __init__(self):
            self.calls = 0

        def get(self, url, params=None, timeout=None):  # noqa: ARG002
            self.calls += 1
            code = 405 if self.calls == 1 else 200
            payload = ({"code": 405, "msg": "操作频繁"} if code == 405 else
                       {"code": 200, "songs": [{"id": 1, "name": "x",
                                                "ar": [], "dt": 1000}]})
            return FakeResponse(payload)

    session = OnceSession()
    client = NeteaseClient(session, retries=3, backoff=0.0, rate_limit_sleep=0.0)
    assert client.songs([1])[1].name == "x"
    assert session.calls == 2


def test_export_removes_stale_file_after_rename(tmp_path):
    """Renaming a playlist changes the on-disk filename; the old one must go."""
    paths = Paths(tmp_path)
    export_all(build_client(), 42, paths)
    stale = next(paths.export_dir.glob("1_*.json"))
    stale.rename(paths.export_dir / "1_old name.json")

    export_all(build_client(), 42, paths)
    assert not (paths.export_dir / "1_old name.json").exists()
    assert len(list(paths.export_dir.glob("*.json"))) == 2
