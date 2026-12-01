"""Configuration, path resolution and small shared helpers."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_NAME = "netease2spotify"

#: Characters that Windows / macOS / POSIX all refuse in file names.
_BAD_FS_CHARS = '\\/:*?"<>|\r\n\t'


def data_dir() -> Path:
    """Per-user state directory (cookies, match cache, export dump)."""
    override = os.environ.get("N2S_HOME")
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP_NAME


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_filename(name: str, limit: int = 80) -> str:
    """Strip characters that break file systems, collapse whitespace."""
    cleaned = "".join("_" if c in _BAD_FS_CHARS else c for c in name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    return (cleaned or "untitled")[:limit]


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError):
        return default


def write_json(path: Path, payload: Any, *, indent: int | None = 1) -> None:
    """Atomic-ish JSON write: temp file in the same dir, then replace."""
    ensure_dir(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=indent)
    tmp.replace(path)


@dataclass
class Paths:
    """All on-disk locations used by a run, rooted at one workspace."""

    root: Path = field(default_factory=lambda: ensure_dir(data_dir()))

    @property
    def credentials(self) -> Path:
        return self.root / "credentials.json"

    @property
    def playlists(self) -> Path:
        return self.root / "playlists.json"

    @property
    def export_index(self) -> Path:
        return self.root / "export_index.json"

    @property
    def export_dir(self) -> Path:
        return ensure_dir(self.root / "export")

    @property
    def match_cache(self) -> Path:
        return self.root / "match_cache.json"

    @property
    def transfer_state(self) -> Path:
        return self.root / "transfer_state.json"

    @property
    def unmatched(self) -> Path:
        return self.root / "unmatched.txt"

    @property
    def report(self) -> Path:
        return self.root / "report.md"

    @property
    def covers(self) -> Path:
        """Tracks skipped only because the artist differed."""
        return self.root / "covers.txt"


def log(message: str = "", *, flush: bool = True) -> None:
    """Progress output; kept separate so a GUI can swap it later."""
    try:
        sys.stdout.write(str(message) + "\n")
        if flush:
            sys.stdout.flush()
    except UnicodeEncodeError:  # legacy console code pages
        sys.stdout.write(str(message).encode("ascii", "replace").decode("ascii") + "\n")
        sys.stdout.flush()
