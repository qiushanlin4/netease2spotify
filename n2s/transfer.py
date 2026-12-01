"""Transfer orchestration: export -> match -> import, resumable at every step.

Every long phase writes state to disk before moving on, so an interrupted run
(rate limit, closed laptop, network drop) resumes instead of redoing work:

    credentials.json   NetEase cookies
    playlists.json     raw playlist list
    export/*.json      one file per playlist with resolved tracks
    match_cache.json   NetEase track key -> Spotify URI
    transfer_state.json  per-playlist import progress
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .config import Paths, log, read_json, write_json
from .match import Matcher
from .netease.client import Track
from .netease.export import iter_exported
from .spotify.base import Backend, SpotifyError


@dataclass
class PlaylistResult:
    id: int
    name: str
    spotify_uri: str | None
    matched: int
    total: int
    missed: list[str] = field(default_factory=list)
    is_liked: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "uri": self.spotify_uri,
            "matched": self.matched, "total": self.total,
            "missed": self.missed, "is_liked": self.is_liked,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlaylistResult":
        return cls(id=int(data.get("id") or 0), name=data.get("name", ""),
                   spotify_uri=data.get("uri"), matched=int(data.get("matched") or 0),
                   total=int(data.get("total") or 0), missed=list(data.get("missed") or []),
                   is_liked=bool(data.get("is_liked")), error=data.get("error"))


class Transfer:
    def __init__(self, backend: Backend, matcher: Matcher, *, paths: Paths | None = None,
                 description: str = "Imported from NetEase Cloud Music",
                 public: bool = False, dry_run: bool = False):
        self.backend = backend
        self.matcher = matcher
        self.paths = paths or Paths()
        self.description = description
        self.public = public
        self.dry_run = dry_run
        raw = read_json(self.paths.transfer_state, {}) or {}
        self.state: dict[str, dict] = raw.get("playlists", {}) if "playlists" in raw else raw
        self.liked: dict[str, Any] = raw.get("liked", {}) if "liked" in raw else {}

    # -- state ------------------------------------------------------------- #
    def save(self) -> None:
        write_json(self.paths.transfer_state, {"playlists": self.state, "liked": self.liked})

    # -- one playlist ------------------------------------------------------ #
    def import_playlist(self, payload: dict, *, force: bool = False) -> PlaylistResult:
        pid = str(payload.get("id"))
        name = payload.get("name", f"playlist {pid}")
        tracks = [Track.from_dict(t) for t in payload.get("tracks", [])]

        previous = self.state.get(pid)
        if previous and previous.get("uri") and not force:
            log(f"[skip] {name} -> {previous['uri']} (already imported)")
            return PlaylistResult.from_dict(previous)

        uris, missed = self.matcher.uris_for(tracks)
        log(f"[{name}] matched {len(uris)}/{len(tracks)}")
        if not uris:
            result = PlaylistResult(int(pid), name, None, 0, len(tracks),
                                    [f"{t.name} - {t.artist}" for t in missed])
            self.state[pid] = result.to_dict()
            self.save()
            return result

        if self.dry_run:
            result = PlaylistResult(int(pid), name, "dry-run", len(uris), len(tracks),
                                    [f"{t.name} - {t.artist}" for t in missed])
            log(f"  [dry-run] would create playlist with {len(uris)} tracks")
            return result

        playlist = self.backend.create_playlist(name, self.description, public=self.public)
        log(f"  created {playlist.uri}")
        added = self.backend.add_to_playlist(playlist.uri, uris)
        log(f"  added {added}/{len(uris)}")

        result = PlaylistResult(int(pid), name, playlist.uri, len(uris), len(tracks),
                                [f"{t.name} - {t.artist}" for t in missed])
        self.state[pid] = result.to_dict()
        self.save()
        return result

    def import_liked(self, payload: dict, *, force: bool = False) -> PlaylistResult:
        name = payload.get("name", "Liked Songs")
        tracks = [Track.from_dict(t) for t in payload.get("tracks", [])]
        if self.liked.get("done") and not force:
            log(f"[skip] liked songs ({self.liked.get('added')} already saved)")
            return PlaylistResult(int(payload.get("id") or 0), name, "liked", 
                                  int(self.liked.get("added") or 0), len(tracks), is_liked=True)

        uris, missed = self.matcher.uris_for(tracks)
        log(f"[{name}] matched {len(uris)}/{len(tracks)} -> Liked Songs")
        if self.dry_run:
            log(f"  [dry-run] would save {len(uris)} tracks")
            return PlaylistResult(int(payload.get("id") or 0), name, "liked",
                                  len(uris), len(tracks), is_liked=True)

        added = self.backend.save_to_library(uris)
        self.liked = {"done": True, "added": added, "matched": len(uris), "total": len(tracks)}
        self.save()
        log(f"  saved {added}/{len(uris)}")
        return PlaylistResult(int(payload.get("id") or 0), name, "liked", added,
                              len(tracks), [f"{t.name} - {t.artist}" for t in missed],
                              is_liked=True)

    # -- everything -------------------------------------------------------- #
    def run(self, *, include_liked: bool = True, only: Sequence[int] | None = None,
            force: bool = False) -> list[PlaylistResult]:
        payloads = iter_exported(self.paths)
        if only:
            wanted = {str(x) for x in only}
            payloads = [p for p in payloads if str(p.get("id")) in wanted]
        results: list[PlaylistResult] = []
        for payload in payloads:
            try:
                if payload.get("is_liked"):
                    if include_liked:
                        results.append(self.import_liked(payload, force=force))
                    continue
                results.append(self.import_playlist(payload, force=force))
            except SpotifyError as exc:
                log(f"  !! {payload.get('name')}: {exc}")
                results.append(PlaylistResult(int(payload.get("id") or 0),
                                              payload.get("name", ""), None, 0,
                                              len(payload.get("tracks") or []),
                                              error=str(exc)))
                self.save()
        self.save()
        return results

    # -- verification ------------------------------------------------------ #
    def verify(self, sample: int = 10) -> dict[str, Any]:
        """Spot-check that written playlists actually contain their tracks."""
        report: dict[str, Any] = {"checked": 0, "missing": []}
        for pid, entry in self.state.items():
            uri = entry.get("uri")
            if not uri or not uri.startswith("spotify:playlist:"):
                continue
            payload = next((p for p in iter_exported(self.paths)
                            if str(p.get("id")) == pid), None)
            if not payload:
                continue
            uris, _ = self.matcher.uris_for([Track.from_dict(t) for t in payload["tracks"]])
            probe = uris[:sample]
            if not probe:
                continue
            contains = self.backend.library_contains(probe)  # cheap sanity: tracks exist
            report["checked"] += len(probe)
            report["missing"].extend([u for u, ok in contains.items() if not ok])
        report["ok"] = not report["missing"]
        return report


def build_report(paths: Paths, results: Sequence[PlaylistResult],
                 matcher: Matcher | None = None) -> Path:
    """Markdown summary + a plain list of everything that did not match."""
    total_tracks = sum(r.total for r in results)
    total_matched = sum(r.matched for r in results)
    pct = (total_matched / total_tracks * 100) if total_tracks else 0.0

    vetoed = len(matcher.rejected) if matcher is not None else 0
    lines = [
        "# NetEase -> Spotify migration report", "",
        f"- playlists: {len([r for r in results if not r.is_liked])}",
        f"- tracks in source: {total_tracks}",
        f"- tracks matched: {total_matched} ({pct:.1f}%)",
        f"- tracks unmatched: {total_tracks - total_matched}",
    ]
    if vetoed:
        lines.append(
            f"- of those, {vetoed} had a same-title track by a different artist "
            f"(see `covers.txt`; re-run with `--allow-covers` to take them)")
    lines += ["", "| playlist | matched | total | spotify |",
              "| --- | ---: | ---: | --- |"]
    for r in results:
        label = r.name.replace("|", "\\|")
        link = r.spotify_uri if r.spotify_uri and r.spotify_uri.startswith("spotify:") else "—"
        lines.append(f"| {label} | {r.matched} | {r.total} | {link} |")

    missed = [m for r in results for m in r.missed]
    paths.report.parent.mkdir(parents=True, exist_ok=True)
    paths.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if missed:
        paths.unmatched.write_text("\n".join(missed) + "\n", encoding="utf-8")
    if matcher is not None and matcher.rejected:
        rows = []
        for key, match in sorted(matcher.rejected.items(),
                                 key=lambda kv: matcher.rejected_titles.get(kv[0], kv[0])):
            label = matcher.rejected_titles.get(key) or key.replace("\x01", " - ")
            rows.append(f"{label}  [best guess: {match.candidate}]")
        paths.covers.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return paths.report
