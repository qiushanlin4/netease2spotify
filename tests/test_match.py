"""Scoring behaviour — the part that decides whether a migration is any good."""

from __future__ import annotations

import pytest

from n2s.match import Matcher, Match, normalize, score
from n2s.netease.client import Track
from n2s.spotify.base import SpotifyTrack


def track(name: str, artist: str, duration: int = 200) -> Track:
    return Track(name=name, artist=artist, duration=duration, album="x")


def cand(name: str, artists: list[str], duration: int = 200) -> SpotifyTrack:
    return SpotifyTrack(uri=f"spotify:track:{abs(hash(name)) % 10**10}",
                        name=name, artists=artists, duration=duration)


# --------------------------------------------------------------------------- #
# normalize
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw,expected", [
    ("稻香 (Live)", "稻香"),
    ("Bohemian Rhapsody - Remastered 2011", "bohemian rhapsody remastered 2011"),
    ("Song【伴奏】", "song"),
    ("  Multiple   Spaces  ", "multiple spaces"),
    ("Numb/Encore", "numb encore"),
    ("", ""),
])
def test_normalize(raw, expected):
    assert normalize(raw) == expected


# --------------------------------------------------------------------------- #
# score
# --------------------------------------------------------------------------- #
def test_exact_match_scores_high():
    s = score(track("稻香", "周杰倫"), cand("稻香", ["周杰倫"]))
    assert s >= 1.0


def test_wrong_artist_loses_to_right_artist():
    base = track("Hello", "Adele")
    right = score(base, cand("Hello", ["Adele"]))
    wrong = score(base, cand("Hello", ["Lionel Richie"]))
    assert right > wrong


def test_title_typo_survives():
    s = score(track("Bohemian Rhapsody", "Queen"), cand("Bohemian Rapshody", ["Queen"]))
    assert s >= 0.62


def test_cover_by_other_artist_below_threshold():
    s = score(track("Creep", "Radiohead"), cand("Creep", ["Postmodern Jukebox"]))
    assert s < 0.62


def test_duration_outlier_is_penalised():
    base = track("Song", "Artist", duration=200)
    close = score(base, cand("Song", ["Artist"], duration=205))
    far = score(base, cand("Song", ["Artist"], duration=400))
    assert close - far == pytest.approx(0.05, abs=1e-6)


def test_cjk_and_latin_do_not_collide():
    s = score(track("晴天", "周杰倫"), cand("Sunny Day", ["Jay Chou"]))
    assert s < 0.62


# --------------------------------------------------------------------------- #
# matcher plumbing
# --------------------------------------------------------------------------- #
def test_matcher_uses_cache_and_threshold(tmp_path, monkeypatch):
    calls = []

    def fake_search(query: str, limit: int):
        calls.append(query)
        return [cand("稻香", ["周杰倫"])]

    from n2s.config import Paths
    paths = Paths(tmp_path)
    matcher = Matcher(fake_search, paths=paths, workers=2)
    tracks = [track("稻香", "周杰倫"), track("稻香", "周杰倫")]
    matcher.resolve_all(tracks, progress=False)

    assert len(calls) == 1, "duplicate tracks must be looked up once"
    assert matcher.hits == 1
    assert paths.match_cache.exists()

    # A fresh matcher loads the cache instead of searching again.
    again = Matcher(fake_search, paths=paths)
    again.resolve(track("稻香", "周杰倫"))
    assert len(calls) == 1


def test_uris_for_dedupes_and_reports_misses(tmp_path):
    def fake_search(query: str, limit: int):
        if "missing" in query.lower():
            return []
        return [cand("hit", ["artist"])]

    from n2s.config import Paths
    matcher = Matcher(fake_search, paths=Paths(tmp_path), workers=1)
    tracks = [track("hit", "artist"), track("hit", "artist"), track("missing", "nobody")]
    matcher.resolve_all(tracks, progress=False)
    uris, missed = matcher.uris_for(tracks)
    assert len(uris) == 1
    assert len(missed) == 1
    assert missed[0].name == "missing"


def test_empty_search_falls_back_to_title(tmp_path):
    seen = []

    def fake_search(query: str, limit: int):
        seen.append(query)
        return [cand("x", ["y"])] if query == "title only" else []

    from n2s.config import Paths
    matcher = Matcher(fake_search, paths=Paths(tmp_path), workers=1)
    matcher.resolve(track("title only", "unknown artist"))
    assert seen == ["title only unknown artist", "title only"]


def test_match_roundtrip():
    match = Match(uri="spotify:track:abc", score=0.91, candidate="x / y")
    assert Match.from_dict(match.to_dict()) == match


def test_rejected_bookkeeping_records_cover(tmp_path):
    """A same-title different-artist pair is kept aside, not silently dropped."""
    from n2s.config import Paths
    paths = Paths(root=tmp_path)
    search = lambda q, n: [cand("Creep", ["Postmodern Jukebox"])]  # noqa: E731
    m = Matcher(search, paths=paths, workers=1)
    track_ = track("Creep", "Radiohead")
    assert m.resolve(track_).uri is None
    assert track_.key() in m.rejected
    assert "Postmodern Jukebox" in m.rejected[track_.key()].candidate


def test_allow_covers_accepts_them(tmp_path):
    from n2s.config import Paths
    paths = Paths(root=tmp_path)
    search = lambda q, n: [cand("Creep", ["Postmodern Jukebox"])]  # noqa: E731
    m = Matcher(search, paths=paths, workers=1, allow_covers=True)
    assert m.resolve(track("Creep", "Radiohead")).uri == search("", 0)[0].uri
    assert not m.rejected


def test_report_lists_rejected_covers(tmp_path):
    from n2s.config import Paths
    from n2s.transfer import PlaylistResult, build_report
    paths = Paths(root=tmp_path)
    search = lambda q, n: [cand("Creep", ["Postmodern Jukebox"])]  # noqa: E731
    m = Matcher(search, paths=paths, workers=1)
    m.resolve(track("Creep", "Radiohead"))
    result = PlaylistResult(id=1, name="mix", spotify_uri="spotify:playlist:x",
                            matched=0, total=1, missed=["Creep - Radiohead"])
    build_report(paths, [result], m)
    text = paths.report.read_text(encoding="utf-8")
    assert "different artist" in text
    assert "Creep - Radiohead" in paths.covers.read_text(encoding="utf-8")
