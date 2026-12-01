"""Spotify side of the bridge."""

from .base import Backend, SpotifyError, SpotifyPlaylist, SpotifyTrack, chunked
from .cli import DesktopCli, find_cli

__all__ = [
    "Backend", "SpotifyError", "SpotifyPlaylist", "SpotifyTrack", "chunked",
    "DesktopCli", "find_cli", "WebApi", "interactive_login",
]


def __getattr__(name: str):
    """Import the Web API backend lazily so the desktop path stays dependency-free."""
    if name in ("WebApi", "interactive_login"):
        from . import web

        return getattr(web, name)
    raise AttributeError(name)
