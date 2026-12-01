"""Thin wrapper over the NetEase web API endpoints this tool needs."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Iterable, Sequence

import requests

from ..config import log

API = "https://music.163.com"
SONG_DETAIL_BATCH = 200
# NetEase reports its own throttling with either code
RATE_LIMIT_CODES = (405, 406)


class ApiError(RuntimeError):
    pass


@dataclass
class Track:
    """A NetEase track, normalised to the fields a matcher cares about."""

    name: str
    artist: str
    album: str = ""
    duration: int = 0          # seconds
    song_id: int = 0

    def key(self) -> str:
        """De-duplication key: same title + artist counts once."""
        return f"{self.name.strip().lower()}\u0001{self.artist.strip().lower()}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Track":
        return cls(name=data.get("name", ""), artist=data.get("artist", ""),
                   album=data.get("album", ""), duration=int(data.get("duration") or 0),
                   song_id=int(data.get("song_id") or 0))


@dataclass
class Playlist:
    id: int
    name: str
    track_count: int = 0
    special_type: int = 0          # 5 == "my liked songs"
    creator_id: int = 0

    @property
    def is_liked(self) -> bool:
        return self.special_type == 5


@dataclass
class ExportResult:
    playlist: Playlist
    tracks: list[Track] = field(default_factory=list)
    file: str | None = None

    @property
    def unique_count(self) -> int:
        return len(self.tracks)


class NeteaseClient:
    def __init__(self, session: requests.Session, *, cookies: dict[str, str] | None = None,
                 retries: int = 8, backoff: float = 0.8, timeout: float = 30.0,
                 rate_limit_sleep: float = 4.0):
        self.session = session
        self.cookies = dict(cookies or {})
        self.retries = retries
        self.backoff = backoff
        self.timeout = timeout
        self.rate_limit_sleep = rate_limit_sleep
        self.song_pause = 0.4

    # -- plumbing ---------------------------------------------------------- #
    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{API}{path}"
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
                if resp.status_code == 200:
                    payload = resp.json()
                    code = payload.get("code", 200)
                    if code in (200, 800, 801, 802, 803):
                        return payload
                    if code in RATE_LIMIT_CODES:
                        # "operation too frequent" — NetEase's rate limit, which
                        # it reports as 405 and 406 depending on the endpoint.
                        # Retried far more patiently than a plain failure,
                        # otherwise a big library loses a few playlists per run.
                        last = ApiError(f"{path} rate limited (code {code})")
                        time.sleep(self.rate_limit_sleep * (attempt + 1))
                        continue
                    raise ApiError(f"{path} returned code {code}: {json.dumps(payload)[:200]}")
                last = ApiError(f"{path} HTTP {resp.status_code}")
            except (requests.RequestException, ValueError, ApiError) as exc:
                last = exc
            time.sleep(self.backoff * (2 ** attempt))
        raise ApiError(f"{path} failed after {self.retries} attempts: {last}")

    # -- account ----------------------------------------------------------- #
    def account(self) -> tuple[int, str]:
        payload = self._get("/api/nuser/account/get")
        account = payload.get("account") or {}
        profile = payload.get("profile") or {}
        uid = account.get("id") or profile.get("userId")
        if not uid:
            raise ApiError("not logged in: no account id in /api/nuser/account/get")
        return int(uid), profile.get("nickname", "")

    def playlists(self, uid: int, *, limit: int = 1000) -> list[Playlist]:
        payload = self._get("/api/user/playlist",
                            {"uid": uid, "offset": 0, "limit": limit})
        items = payload.get("playlist") or []
        return [Playlist(id=p["id"], name=p.get("name", ""),
                         track_count=p.get("trackCount") or 0,
                         special_type=p.get("specialType") or 0,
                         creator_id=(p.get("creator") or {}).get("userId") or 0)
                for p in items]

    # -- track resolution -------------------------------------------------- #
    def playlist_track_ids(self, playlist_id: int) -> list[int]:
        """Full, ordered track id list (the v6 detail endpoint caps `tracks`)."""
        payload = self._get(f"/api/v6/playlist/detail",
                            {"id": playlist_id, "n": 1000, "s": 0})
        playlist = payload.get("playlist") or {}
        ids = [(x or {}).get("id") for x in (playlist.get("trackIds") or [])]
        ids = [int(i) for i in ids if i]
        if not ids:
            # Fall back to the inline track list when trackIds is absent.
            ids = [int(t["id"]) for t in (playlist.get("tracks") or []) if t.get("id")]
        return ids

    def songs(self, song_ids: Sequence[int]) -> dict[int, Track]:
        """Batch-resolve ids through /api/song/detail (max 200 per call)."""
        out: dict[int, Track] = {}
        ids = list(dict.fromkeys(int(i) for i in song_ids))
        for start in range(0, len(ids), SONG_DETAIL_BATCH):
            chunk = ids[start:start + SONG_DETAIL_BATCH]
            payload = self._get("/api/song/detail", {"ids": json.dumps(chunk)})
            for song in payload.get("songs") or []:
                track = self._to_track(song)
                if track is not None:
                    out[track.song_id] = track
            if start + SONG_DETAIL_BATCH < len(ids):
                time.sleep(max(0.0, self.song_pause))
        return out

    @staticmethod
    def _to_track(song: dict[str, Any]) -> Track | None:
        if not song or not song.get("id"):
            return None
        # /api/song/detail uses `artists`/`album`; some payloads use ar/al.
        artists = song.get("artists") or song.get("ar") or []
        album = song.get("album") or song.get("al") or {}
        return Track(
            name=(song.get("name") or "").strip(),
            artist=", ".join((a or {}).get("name", "") for a in artists).strip(", "),
            album=(album.get("name") or "").strip(),
            duration=int((song.get("duration") or song.get("dt") or 0) // 1000),
            song_id=int(song["id"]),
        )

    # -- convenience ------------------------------------------------------- #
    def playlist_tracks(self, playlist_id: int, *, dedupe: bool = True) -> list[Track]:
        ids = self.playlist_track_ids(playlist_id)
        by_id = self.songs(ids)
        tracks: list[Track] = []
        seen: set[str] = set()
        for sid in ids:
            track = by_id.get(sid)
            if track is None:
                continue
            key = track.key()
            if dedupe and key in seen:
                continue
            seen.add(key)
            tracks.append(track)
        return tracks


def export_playlist(client: NeteaseClient, playlist: Playlist) -> list[Track]:
    tracks = client.playlist_tracks(playlist.id)
    log(f"  {playlist.id}\t{len(tracks):>5}\t{playlist.name}")
    return tracks
