"""Transfer engine + backends, using a stub backend (no network, no Spotify)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from n2s.config import Paths, read_json, write_json
from n2s.match import Matcher
from n2s.netease.client import Track
from n2s.transfer import PlaylistResult, Transfer, build_report


class StubBackend:
    """Records writes, answers searches from a fixed table."""

    name = "stub"

    def __init__(self, table=None, fail_on=None):
        self.table = table or {}
        self.fail_on = fail_on
        self.playlists = {}
        self.saved = []
        self._next = 0

    def check(self):
        return "stub ok"

    def me(self):
        return {"id": "u", "display_name": "stub"}

    def search_track(self, query, limit=5):
        from n2s.spotify.base import SpotifyTrack
        hits = self.table.get(query.lower(), [])
        return [SpotifyTrack(uri=f"spotify:track:{h}", name=h, artists=["A"])
                for h in hits][:limit]

    def create_playlist(self, name, description="", *, public=False):
        from n2s.spotify.base import SpotifyPlaylist
        if self.fail_on and self.fail_on in name:
            from n2s.spotify.base import SpotifyError
            raise SpotifyError("boom")
        self._next += 1
        uri = f"spotify:playlist:{self._next}"
        self.playlists[name] = []
        return SpotifyPlaylist(uri=uri, name=name)

    def add_to_playlist(self, playlist_uri, track_uris):
        name = next((k for k, v in self.playlists.items() if v is not None), None)
        self.playlists.setdefault(playlist_uri, [])
        self.playlists[playlist_uri].extend(track_uris)
        return len(track_uris)

    def save_to_library(self, track_uris):
        self.saved.extend(track_uris)
        return len(track_uris)

    def library_contains(self, track_uris):
        return {u: True for u in track_uris}


def make_paths(tmp_path, playlists):
    paths = Paths(tmp_path)
    index = []
    for pid, name, names, liked in playlists:
        tracks = [Track(name=n, artist="A", duration=100).to_dict() for n in names]
        target = paths.export_dir / f"{pid}_{name}.json"
        write_json(target, {"id": pid, "name": name, "is_liked": liked,
                            "tracks": tracks})
        index.append({"id": pid, "name": name, "count": len(tracks),
                      "file": str(target), "is_liked": liked})
    write_json(paths.export_index, index)
    return paths


def matcher_for(backend, paths):
    return Matcher(lambda q, n: backend.search_track(q, limit=n), paths=paths, workers=2)


# --------------------------------------------------------------------------- #
def test_import_creates_playlist_and_state(tmp_path):
    backend = StubBackend({"one a": ["one"], "two a": ["two"]})
    paths = make_paths(tmp_path, [(1, "Mix", ["One", "Two"], False)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="One", artist="A"), Track(name="Two", artist="A")],
                        progress=False)

    transfer = Transfer(backend, matcher, paths=paths)
    results = transfer.run(include_liked=False)

    assert len(results) == 1
    assert results[0].spotify_uri == "spotify:playlist:1"
    assert results[0].matched == 2
    state = read_json(paths.transfer_state)
    assert state["playlists"]["1"]["uri"] == "spotify:playlist:1"


def test_second_run_skips_existing(tmp_path):
    backend = StubBackend({"one a": ["one"]})
    paths = make_paths(tmp_path, [(1, "Mix", ["One"], False)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="One", artist="A")], progress=False)

    Transfer(backend, matcher, paths=paths).run(include_liked=False)
    created = dict(backend.playlists)
    Transfer(backend, matcher, paths=paths).run(include_liked=False)
    assert backend.playlists == created, "playlist must not be created twice"


def test_force_reimports(tmp_path):
    backend = StubBackend({"one a": ["one"]})
    paths = make_paths(tmp_path, [(1, "Mix", ["One"], False)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="One", artist="A")], progress=False)

    Transfer(backend, matcher, paths=paths).run(include_liked=False)
    Transfer(backend, matcher, paths=paths).run(include_liked=False, force=True)
    assert len([k for k in backend.playlists if k.startswith("spotify:")]) == 2


def test_liked_songs_go_to_library(tmp_path):
    backend = StubBackend({"one a": ["one"]})
    paths = make_paths(tmp_path, [(2, "Liked", ["One"], True)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="One", artist="A")], progress=False)

    results = Transfer(backend, matcher, paths=paths).run(include_liked=True)
    assert backend.saved == ["spotify:track:one"]
    assert results[0].is_liked
    assert read_json(paths.transfer_state)["liked"]["done"] is True


def test_liked_skipped_when_no_liked(tmp_path):
    backend = StubBackend({"one a": ["one"]})
    paths = make_paths(tmp_path, [(2, "Liked", ["One"], True)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="One", artist="A")], progress=False)

    assert Transfer(backend, matcher, paths=paths).run(include_liked=False) == []
    assert backend.saved == []


def test_dry_run_writes_nothing(tmp_path):
    backend = StubBackend({"one a": ["one"]})
    paths = make_paths(tmp_path, [(1, "Mix", ["One"], False)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="One", artist="A")], progress=False)

    results = Transfer(backend, matcher, paths=paths, dry_run=True).run(include_liked=False)
    assert results[0].spotify_uri == "dry-run"
    assert backend.playlists == {}


def test_only_filter(tmp_path):
    backend = StubBackend({"one a": ["one"], "two a": ["two"]})
    paths = make_paths(tmp_path, [(1, "A", ["One"], False), (2, "B", ["Two"], False)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="One", artist="A"), Track(name="Two", artist="A")],
                        progress=False)

    results = Transfer(backend, matcher, paths=paths).run(include_liked=False, only=[2])
    assert [r.name for r in results] == ["B"]


def test_failed_playlist_is_recorded_not_fatal(tmp_path):
    backend = StubBackend({"ok a": ["ok"], "bad a": ["bad"]}, fail_on="Bad")
    paths = make_paths(tmp_path, [(1, "Ok", ["Ok"], False), (2, "Bad", ["Bad"], False)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="Ok", artist="A"), Track(name="Bad", artist="A")],
                        progress=False)

    results = Transfer(backend, matcher, paths=paths).run(include_liked=False)
    assert len(results) == 2
    assert results[1].error and "boom" in results[1].error
    assert read_json(paths.transfer_state)["playlists"]["1"]["uri"]


def test_playlist_with_no_matches_is_not_created(tmp_path):
    backend = StubBackend({})
    paths = make_paths(tmp_path, [(1, "Empty", ["Nothing"], False)])
    matcher = matcher_for(backend, paths)
    matcher.resolve_all([Track(name="Nothing", artist="A")], progress=False)

    results = Transfer(backend, matcher, paths=paths).run(include_liked=False)
    assert results[0].spotify_uri is None
    assert backend.playlists == {}
    assert results[0].missed == ["Nothing - A"]


# --------------------------------------------------------------------------- #
def test_report_counts_and_unmatched(tmp_path):
    backend = StubBackend({})
    paths = make_paths(tmp_path, [(1, "Mix", ["A", "B"], False)])
    matcher = matcher_for(backend, paths)
    results = [PlaylistResult(1, "Mix", "spotify:playlist:1", 3, 4, ["B - A"])]
    path = build_report(paths, results, matcher)

    text = path.read_text(encoding="utf-8")
    assert "tracks matched: 3 (75.0%)" in text
    assert "spotify:playlist:1" in text
    assert paths.unmatched.read_text(encoding="utf-8").strip() == "B - A"


def test_report_escapes_pipes(tmp_path):
    paths = Paths(tmp_path)
    build_report(paths, [PlaylistResult(1, "a|b", None, 0, 0)])
    assert "a\\|b" in paths.report.read_text(encoding="utf-8")
