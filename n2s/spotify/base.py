"""Backend-agnostic Spotify interface.

Two implementations exist:

* :class:`n2s.spotify.cli.DesktopCli` — drives the CLI that ships with the
  Spotify desktop client, so the already-logged-in desktop app does the work.
  Zero OAuth setup, Windows/macOS/Linux wherever the app runs.
* :class:`n2s.spotify.web.WebApi` — full Spotify Web API with an OAuth PKCE
  flow. Works headless; needs a (free) Spotify developer app.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Protocol, Sequence, runtime_checkable


@dataclass
class SpotifyTrack:
    uri: str
    name: str
    artists: list[str] = field(default_factory=list)
    album: str = ""
    duration: int = 0        # seconds

    def label(self) -> str:
        return f"{self.name} / {', '.join(self.artists)}"


@dataclass
class SpotifyPlaylist:
    uri: str
    name: str


class SpotifyError(RuntimeError):
    pass


@runtime_checkable
class Backend(Protocol):
    """Minimum surface the transfer engine needs."""

    name: str

    def check(self) -> str:
        """Return a human-readable status line, raise SpotifyError if unusable."""

    def me(self) -> dict:
        """Current user info (id, display_name, product, ...)."""

    def search_track(self, query: str, limit: int = 5) -> list[SpotifyTrack]:
        """Search the catalogue; ``[]`` when nothing matched."""

    def create_playlist(self, name: str, description: str = "",
                        *, public: bool = False) -> SpotifyPlaylist:
        """Create a playlist in the current user's library."""

    def add_to_playlist(self, playlist_uri: str, track_uris: Sequence[str]) -> int:
        """Append tracks; return how many the backend accepted."""

    def save_to_library(self, track_uris: Sequence[str]) -> int:
        """Add tracks to Liked Songs; return how many were accepted."""

    def library_contains(self, track_uris: Sequence[str]) -> dict[str, bool]:
        """Membership check, used for verification after a write."""


def chunked(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]
