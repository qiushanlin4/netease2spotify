"""Fuzzy track matching: NetEase track -> best Spotify candidate.

The scorer is deliberately explainable rather than clever. A candidate earns
points for

* title similarity (difflib ratio, with a bonus for exact/substring matches)
* artist similarity (weighted at 0.65, and capped at 0.85 for anything short of
  an exact hit — a right artist with a slightly different title — remaster,
  live, feat. credit — is usually the correct track, while a right title by
  another artist usually is not)
* a small penalty when durations disagree by more than 25 s

Threshold defaults to 0.62, tuned on an 8k-track library: below that the
false-positive rate climbs sharply on short titles.
"""

from __future__ import annotations

import difflib
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .config import Paths, read_json, write_json
from .netease.client import Track

# Bracketed noise: "(Remastered 2011)", "[Live]", "（伴奏）"
_BRACKETS = re.compile(r"\(.*?\)|\[.*?\]|（.*?）|【.*?】|\{.*?\}")
# Everything that is not a letter, digit or CJK ideograph
_JUNK = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")

DEFAULT_THRESHOLD = 0.62
DURATION_TOLERANCE = 25          # seconds
ARTIST_CAP = 0.85
ARTIST_VETO = 0.30               # below this the acts are simply different
VETO_FACTOR = 0.40
CACHE_VERSION = 3

_CJK = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _is_latin(text: str) -> bool:
    return bool(text) and not _CJK.search(text)


def normalize(text: str) -> str:
    """Lowercase, strip bracketed suffixes, collapse punctuation."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).lower()
    text = _BRACKETS.sub(" ", text)
    text = _JUNK.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def assess(track: Track, candidate: Any) -> tuple[float, bool]:
    """Return ``(similarity, artist_vetoed)``.

    ``artist_vetoed`` is True when the two acts are clearly different Latin
    names; such a pair is a cover or a re-upload, and the caller decides
    whether to accept it (``--allow-covers``).
    """
    title, cand_title = normalize(track.name), normalize(candidate.name)
    artist = normalize(track.artist)
    cand_artist = normalize(" ".join(getattr(candidate, "artists", []) or []))

    value = difflib.SequenceMatcher(None, title, cand_title).ratio()
    if title and title == cand_title:
        value += 0.35
    elif title and (title in cand_title or cand_title in title):
        value += 0.15

    artist_sim = difflib.SequenceMatcher(None, artist, cand_artist).ratio()
    if artist and (artist in cand_artist or cand_artist in artist
                   or artist.split()[0] in cand_artist):
        artist_sim = max(artist_sim, 0.9)
    # Fuzzy-only artist agreement (typos, transliteration) must not carry a
    # different artist over the line on its own.
    value += 0.65 * min(artist_sim, ARTIST_CAP)

    # Two unrelated Latin-language acts are a different recording, however
    # identical the title is. Skip the veto when either side is CJK: the same
    # act is routinely credited as 周杰伦 and 周杰倫, or 陈奕迅 and Eason Chan,
    # and no character-level ratio survives that mapping.
    vetoed = (artist_sim < ARTIST_VETO and _is_latin(artist) and _is_latin(cand_artist))
    if vetoed:
        value *= VETO_FACTOR
    elif (track.duration and (getattr(candidate, "duration", 0) or 0)
          and abs(candidate.duration - track.duration) > DURATION_TOLERANCE):
        value -= 0.05
    return value, vetoed


def score(track: Track, candidate: Any) -> float:
    """Similarity in roughly [0, 1.4]; >= threshold means "accept"."""
    return assess(track, candidate)[0]


@dataclass
class Match:
    uri: str | None
    score: float
    candidate: str | None = None

    def to_dict(self) -> dict:
        return {"uri": self.uri, "score": round(self.score, 3),
                "matched": self.candidate}

    @classmethod
    def from_dict(cls, data: dict) -> "Match":
        return cls(uri=data.get("uri"), score=float(data.get("score") or 0),
                   candidate=data.get("matched"))

    @property
    def ok(self) -> bool:
        return bool(self.uri)


SearchFn = Callable[[str, int], Sequence[Any]]


class Matcher:
    """Resolves NetEase tracks to Spotify URIs, persisted in a JSON cache."""

    def __init__(self, search: SearchFn, *, paths: Paths | None = None,
                 threshold: float = DEFAULT_THRESHOLD, workers: int = 8,
                 limit: int = 5, verbose: bool = False, allow_covers: bool = False):
        self.search = search
        self.paths = paths or Paths()
        self.threshold = threshold
        self.workers = max(1, workers)
        self.limit = limit
        self.verbose = verbose
        self.allow_covers = allow_covers
        self._lock = threading.Lock()
        raw = read_json(self.paths.match_cache, {}) or {}
        self.cache: dict[str, Match] = {
            k: Match.from_dict(v) for k, v in raw.items()
            if isinstance(v, dict) and v.get("v", CACHE_VERSION) == CACHE_VERSION
        }
        # Track keys whose best candidate was rejected only because the artist
        # differed. Kept for the report: these are what --allow-covers recovers.
        self.rejected: dict[str, Match] = {}
        # Cache keys are normalised, so keep the as-written names for the report.
        self.rejected_titles: dict[str, str] = {}

    # -- cache ------------------------------------------------------------- #
    def save(self) -> None:
        payload = {k: {**v.to_dict(), "v": CACHE_VERSION} for k, v in self.cache.items()}
        write_json(self.paths.match_cache, payload)

    def get(self, track: Track) -> Match | None:
        return self.cache.get(track.key())

    def __len__(self) -> int:
        return len(self.cache)

    @property
    def hits(self) -> int:
        return sum(1 for m in self.cache.values() if m.ok)

    # -- single lookup ----------------------------------------------------- #
    def resolve(self, track: Track) -> Match:
        cached = self.cache.get(track.key())
        if cached is not None:
            return cached

        query = f"{track.name} {track.artist}".strip()
        candidates = self._search_with_fallback(query, track.name)
        vetoed: Match | None = None

        if not candidates:
            match = Match(uri=None, score=0.0, candidate=None)
        else:
            scored = []
            for cand in candidates:
                value, blocked = assess(track, cand)
                # `score` deflates vetoed pairs; keep the raw agreement so the
                # report can tell "different artist" apart from "no good hit".
                raw = value / VETO_FACTOR if blocked else value
                scored.append((raw, blocked, value, cand))
            scored.sort(key=lambda row: row[2], reverse=True)
            raw, blocked, value, best = scored[0]
            effective = raw if self.allow_covers else value
            label = f"{best.name} / {', '.join(getattr(best, 'artists', []) or [])}"
            accepted = effective >= self.threshold
            match = Match(uri=best.uri if accepted else None,
                          score=effective, candidate=label)
            if not accepted and blocked and raw >= self.threshold:
                vetoed = match

        with self._lock:
            self.cache[track.key()] = match
            if vetoed is not None:
                self.rejected[track.key()] = vetoed
                self.rejected_titles[track.key()] = f"{track.name} - {track.artist}"
        return match

    def _search_with_fallback(self, query: str, title: str) -> list[Any]:
        for attempt in range(2):
            try:
                found = list(self.search(query, self.limit))
            except Exception:  # noqa: BLE001 — a search hiccup must not abort a run
                found = []
            if found:
                return found
            if attempt == 0 and title.strip() != query:
                query = title
                continue
            break
        return []

    # -- bulk -------------------------------------------------------------- #
    def resolve_all(self, tracks: Iterable[Track], *, progress: bool = True) -> dict[str, Match]:
        todo = [t for t in tracks if t.key() not in self.cache]
        total = len(todo)
        if progress:
            print(f"matching {total} new tracks ({len(self.cache)} cached, "
                  f"{self.hits} hits)", flush=True)
        done = 0
        last_flush = time.time()

        def work(track: Track) -> None:
            self.resolve(track)

        if total:
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                futures = [pool.submit(work, t) for t in todo]
                for future in as_completed(futures):
                    future.result()
                    done += 1
                    if progress and (done % 100 == 0 or done == total):
                        print(f"  {done}/{total}", flush=True)
                    if time.time() - last_flush > 30:
                        self.save()
                        last_flush = time.time()
        self.save()
        if progress:
            print(f"matched {self.hits}/{len(self.cache)}", flush=True)
        return self.cache

    # -- helpers ----------------------------------------------------------- #
    def uris_for(self, tracks: Sequence[Track]) -> tuple[list[str], list[Track]]:
        """De-duplicated URIs plus the tracks that did not match."""
        uris: list[str] = []
        seen: set[str] = set()
        missed: list[Track] = []
        for track in tracks:
            match = self.cache.get(track.key())
            if match and match.ok and match.uri not in seen:
                seen.add(match.uri)
                uris.append(match.uri)
            elif not (match and match.ok):
                missed.append(track)
        return uris, missed
