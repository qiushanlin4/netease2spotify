"""Dump every playlist of an account to JSON (the "source of truth" step)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from ..config import Paths, log, safe_filename, write_json, read_json
from .client import NeteaseClient, Playlist, Track


@dataclass
class ExportEntry:
    id: int
    name: str
    count: int
    file: str | None
    is_liked: bool = False

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "count": self.count,
                "file": self.file, "is_liked": self.is_liked}


def _existing_file(paths: Paths, playlist: Playlist) -> Path | None:
    """A file from an earlier run, if this playlist was already exported."""
    hits = sorted(paths.export_dir.glob(f"{playlist.id}_*.json"))
    return hits[0] if hits else None


def _stale_file(paths: Paths, playlist: Playlist, expected: Path) -> Path | None:
    """An older export of the same playlist under a different filename."""
    for candidate in sorted(paths.export_dir.glob(f"{playlist.id}_*.json")):
        if candidate != expected:
            return candidate
    return None


def _export_one(client: NeteaseClient, playlist: Playlist, paths: Paths,
                skip_empty: bool) -> ExportEntry:
    tracks = client.playlist_tracks(playlist.id)
    if skip_empty and not tracks:
        log(f"  -- {playlist.id}\t    0\t{playlist.name} (empty, skipped)")
        return ExportEntry(playlist.id, playlist.name, 0, None, playlist.is_liked)

    target = paths.export_dir / f"{playlist.id}_{safe_filename(playlist.name)}.json"
    # A renamed playlist would otherwise leave the old file behind, so the
    # directory grows a stale twin that no index entry points at.
    stale = _stale_file(paths, playlist, target)
    if stale is not None:
        stale.unlink(missing_ok=True)
    write_json(target, {
        "id": playlist.id,
        "name": playlist.name,
        "is_liked": playlist.is_liked,
        "tracks": [t.to_dict() for t in tracks],
    })
    log(f"  {playlist.id}\t{len(tracks):>5}\t{playlist.name}"
        + ("  [liked]" if playlist.is_liked else ""))
    return ExportEntry(playlist.id, playlist.name, len(tracks), str(target),
                       playlist.is_liked)


def export_all(client: NeteaseClient, uid: int, paths: Paths, *,
               include_liked: bool = True, skip_empty: bool = False,
               retry_passes: int = 2, retry_delay: float = 20.0) -> list[ExportEntry]:
    """Write ``<id>_<name>.json`` per playlist and refresh ``export_index.json``.

    NetEase throttles hard ("operation too frequent", code 405/406), so a
    playlist that fails is retried in a later pass instead of dropped — a big
    account would otherwise lose a different handful of playlists every run.
    """
    playlists = client.playlists(uid)
    log(f"account uid={uid}: {len(playlists)} playlists")
    wanted = [p for p in playlists if not (p.is_liked and not include_liked)]

    entries: dict[int, ExportEntry] = {}
    pending = list(wanted)
    for attempt in range(retry_passes + 1):
        failed: list[Playlist] = []
        for playlist in pending:
            try:
                entries[playlist.id] = _export_one(client, playlist, paths, skip_empty)
            except Exception as exc:  # noqa: BLE001 — one bad playlist must not kill the run
                log(f"  !! {playlist.name}: {exc}")
                failed.append(playlist)
        if not failed:
            break
        pending = failed
        if attempt < retry_passes:
            log(f"retrying {len(failed)} playlist(s) in {retry_delay:.0f}s")
            time.sleep(retry_delay)

    # A playlist that still failed keeps its previous export, so a throttled run
    # never silently shrinks the library.
    for playlist in pending:
        prior = _existing_file(paths, playlist)
        if prior is not None:
            payload = read_json(prior, None) or {}
            count = len(payload.get("tracks", []))
            log(f"  == {playlist.name}: keeping earlier export ({count} tracks)")
            entries[playlist.id] = ExportEntry(playlist.id, playlist.name, count,
                                               str(prior), playlist.is_liked)
        else:
            entries[playlist.id] = ExportEntry(playlist.id, playlist.name, 0, None,
                                               playlist.is_liked)

    ordered = [entries[p.id] for p in wanted if p.id in entries]
    write_json(paths.export_index, [e.to_dict() for e in ordered])
    total = sum(e.count for e in ordered)
    missing = [e.name for e in ordered if not e.file]
    log(f"exported {len(ordered) - len(missing)}/{len(ordered)} playlists, "
        f"{total} tracks -> {paths.export_dir}")
    if missing:
        log(f"failed: {', '.join(missing)}")
    return ordered


def iter_exported(paths: Paths) -> list[dict]:
    """Load the export index, skipping entries whose file vanished."""
    index = read_json(paths.export_index, []) or []
    out = []
    for item in index:
        if not item.get("file") or not Path(item["file"]).exists():
            continue
        payload = read_json(Path(item["file"]), None)
        if not payload:
            continue
        payload.setdefault("is_liked", item.get("is_liked", False))
        out.append(payload)
    return out


def load_tracks(paths: Paths) -> list[Track]:
    """Every unique track across the whole export, order preserved."""
    tracks: list[Track] = []
    seen: set[str] = set()
    for payload in iter_exported(paths):
        for raw in payload.get("tracks", []):
            track = Track.from_dict(raw)
            key = track.key()
            if key in seen:
                continue
            seen.add(key)
            tracks.append(track)
    return tracks


def write_side_forms(paths: Paths, *, csv_dir: Path | None = None,
                     txt_dir: Path | None = None) -> None:
    """Optional CSV / TXT dumps for third-party importers (TuneMyMusic etc.)."""
    import csv

    payloads = iter_exported(paths)
    if csv_dir is not None:
        csv_dir.mkdir(parents=True, exist_ok=True)
        all_rows = []
        for payload in payloads:
            with (csv_dir / f"{payload['id']}.csv").open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(["Track", "Artist", "Album", "DurationSeconds", "ISRC"])
                for t in payload["tracks"]:
                    writer.writerow([t.get("name", ""), t.get("artist", ""),
                                     t.get("album", ""), t.get("duration", 0), ""])
                    all_rows.append([payload["name"], t.get("name", ""),
                                     t.get("artist", ""), t.get("album", "")])
        with (csv_dir / "_ALL.csv").open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["Playlist", "Track", "Artist", "Album"])
            writer.writerows(all_rows)
        log(f"csv -> {csv_dir} ({len(all_rows)} rows)")

    if txt_dir is not None:
        txt_dir.mkdir(parents=True, exist_ok=True)
        all_lines = []
        for payload in payloads:
            lines = [f"{t.get('name', '')} - {t.get('artist', '')}" for t in payload["tracks"]]
            (txt_dir / f"{safe_filename(payload['name'])}.txt").write_text(
                "\n".join(lines), encoding="utf-8")
            all_lines.extend(lines)
        (txt_dir / "_ALL.txt").write_text("\n".join(all_lines), encoding="utf-8")
        log(f"txt -> {txt_dir} ({len(all_lines)} lines)")
