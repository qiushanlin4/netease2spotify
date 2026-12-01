"""Spotify desktop-client CLI backend.

The Spotify desktop app (1.2.4x+) ships ``spotify_cli`` next to the app. It
talks to the running client over a local socket, which means it inherits the
desktop session: no OAuth app, no redirect URI, no token storage. That is the
whole reason this project can promise "no client secret needed".
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from .base import SpotifyError, SpotifyPlaylist, SpotifyTrack, chunked

_URI_RE = re.compile(r"spotify:(?:playlist|track|album|artist):[A-Za-z0-9]+")

#: Where each platform keeps the CLI. Checked in order.
CANDIDATES = {
    "win32": [
        Path(os.environ.get("APPDATA", "")) / "Spotify" / "spotify_cli.exe",
        Path(r"C:\Program Files\WindowsApps"),  # scanned separately below
    ],
    "darwin": [
        Path("/Applications/Spotify.app/Contents/MacOS/spotify_cli"),
        Path.home() / "Applications" / "Spotify.app" / "Contents" / "MacOS" / "spotify_cli",
    ],
    "linux": [
        Path.home() / ".var" / "app" / "com.spotify.Client" / "config" / "spotify" / "spotify_cli",
        Path("/usr/lib/spotify/spotify_cli"),
        Path("/opt/spotify/spotify_cli"),
    ],
}


def find_cli(explicit: str | os.PathLike | None = None) -> Path:
    """Locate ``spotify_cli``; raises with a helpful message when missing."""
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path
        raise SpotifyError(f"--cli path does not exist: {path}")

    env = os.environ.get("N2S_SPOTIFY_CLI")
    if env and Path(env).is_file():
        return Path(env)

    found = shutil.which("spotify_cli")
    if found:
        return Path(found)

    for candidate in CANDIDATES.get(sys.platform, []):
        if candidate.is_file():
            return candidate

    # Windows Store installs land under WindowsApps\SpotifyAB.SpotifyMusic_*\Spotify
    if sys.platform == "win32":
        root = Path(r"C:\Program Files\WindowsApps")
        if root.exists():
            for pkg in sorted(root.glob("SpotifyAB.SpotifyMusic_*"), reverse=True):
                for cli in pkg.glob("**/spotify_cli.exe"):
                    return cli

    raise SpotifyError(
        "spotify_cli not found. Start the Spotify desktop app once (it ships with "
        "the client), then pass --cli/path or set N2S_SPOTIFY_CLI."
    )


class DesktopCli:
    """Implements :class:`n2s.spotify.base.Backend` over subprocess calls."""

    name = "desktop-cli"
    APP_NAMES = {"win32": "Spotify.exe", "darwin": "Spotify", "linux": "spotify"}

    def __init__(self, cli: str | os.PathLike | None = None, *, timeout: float = 180.0,
                 verbose: bool = False):
        self.cli = find_cli(cli)
        self.timeout = timeout
        self.verbose = verbose

    # -- process plumbing -------------------------------------------------- #
    def _run(self, args: Sequence[str], *, json_out: bool = True,
             stdin: str | None = None, timeout: float | None = None) -> str:
        cmd = [str(self.cli), *args]
        if json_out:
            cmd += ["--format", "json"]
        if self.verbose:
            print("    $ " + " ".join(cmd[:8]) + (" …" if len(cmd) > 8 else ""), flush=True)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                  input=stdin, timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise SpotifyError(f"spotify_cli timed out: {' '.join(args[:3])}") from exc
        except FileNotFoundError as exc:
            raise SpotifyError(f"cannot execute {self.cli}") from exc
        if proc.returncode != 0 and not proc.stdout.strip():
            raise SpotifyError((proc.stderr or proc.stdout).strip()[:400]
                               or f"spotify_cli exited {proc.returncode}")
        return proc.stdout

    def _json(self, args: Sequence[str], **kwargs: Any) -> Any:
        raw = self._run(args, json_out=True, **kwargs).strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # Batch mode emits one JSON object per line.
            for line in raw.splitlines():
                line = line.strip()
                if line.startswith("{"):
                    try:
                        return json.loads(line)
                    except json.JSONDecodeError:
                        continue
            return None

    # -- process lifecycle ------------------------------------------------- #
    def app_running(self) -> bool:
        exe = self.APP_NAMES.get(sys.platform)
        if not exe:
            return True
        try:
            if sys.platform == "win32":
                out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {exe}"],
                                     capture_output=True, text=True, timeout=20).stdout
                return exe.lower() in out.lower()
            out = subprocess.run(["pgrep", "-f", exe], capture_output=True,
                                 text=True, timeout=20).stdout
            return bool(out.strip())
        except (OSError, subprocess.SubprocessError):
            return True

    def ensure_app(self, wait: float = 25.0) -> None:
        """The CLI needs the desktop app up; start it when it is not."""
        if self.app_running():
            return
        print("  starting the Spotify desktop app …", flush=True)
        try:
            self._run(["open"], json_out=False, timeout=60)
        except SpotifyError:
            if sys.platform == "win32":
                guess = Path(os.environ.get("APPDATA", "")) / "Spotify" / "Spotify.exe"
                if guess.is_file():
                    subprocess.Popen([str(guess)], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-a", "Spotify"])
        deadline = time.time() + wait
        while time.time() < deadline:
            if self.app_running():
                time.sleep(2.0)
                return
            time.sleep(1.0)
        raise SpotifyError("Spotify desktop app did not start")

    def _retry(self, fn, *, attempts: int = 4, delay: float = 2.0, what: str = "operation"):
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                return fn()
            except SpotifyError as exc:
                last = exc
                if "connection failed" not in str(exc).lower() and attempt >= 1:
                    raise
                time.sleep(delay * (attempt + 1))
        raise SpotifyError(f"{what} failed after {attempts} attempts: {last}")

    # -- Backend API ------------------------------------------------------- #
    def check(self) -> str:
        raw = self._run(["status"], json_out=False).strip()
        if "Logged in: Yes" not in raw and "logged in" not in raw.lower():
            raise SpotifyError(f"Spotify desktop is not logged in:\n{raw[:300]}")
        return raw.splitlines()[0] if raw else "ok"

    def me(self) -> dict:
        data = self._json(["me"]) or {}
        return data if isinstance(data, dict) else {}

    def search_track(self, query: str, limit: int = 5) -> list[SpotifyTrack]:
        data = self._json(["search", query, "--type", "track", "--limit", str(limit)]) or {}
        tracks = []
        for item in data.get("tracks") or []:
            uri = item.get("uri")
            if not uri:
                continue
            tracks.append(SpotifyTrack(
                uri=uri,
                name=item.get("name", ""),
                artists=list(item.get("artists") or []),
                album=item.get("album", "") or "",
                duration=int(item.get("duration") or 0),
            ))
        return tracks

    def lookup(self, uris: Sequence[str], *, fields: str = "") -> list[dict]:
        if not uris:
            return []
        args = ["lookup", *uris]
        if fields:
            args += ["--fields", fields]
        data = self._json(args)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("items") or [data]
        return []

    def create_playlist(self, name: str, description: str = "",
                        *, public: bool = False) -> SpotifyPlaylist:
        args = ["playlist", "create", name]
        if description:
            args += ["--description", description]
        if public:
            args.append("--public")

        def attempt() -> SpotifyPlaylist:
            data = self._json(args)
            uri = None
            if isinstance(data, dict):
                uri = data.get("uri")
            if not uri:  # text-mode fallback
                raw = self._run(args, json_out=False)
                match = _URI_RE.search(raw)
                uri = match.group(0) if match else None
            if not uri:
                raise SpotifyError(f"playlist create returned no uri: {str(data)[:200]}")
            return SpotifyPlaylist(uri=uri, name=name)

        return self._retry(attempt, attempts=6, delay=3.0, what="playlist create")

    def add_to_playlist(self, playlist_uri: str, track_uris: Sequence[str]) -> int:
        added = 0
        for chunk in chunked(list(track_uris), 100):
            def attempt(chunk=chunk) -> bool:
                data = self._json(["playlist", "add", playlist_uri, *chunk])
                if isinstance(data, dict):
                    return data.get("ok", True) is not False
                return True
            try:
                self._retry(attempt, attempts=5, delay=2.0, what="playlist add")
                added += len(chunk)
            except SpotifyError:
                pass  # keep going; caller compares against playlist length
            time.sleep(0.6)
        return added

    def save_to_library(self, track_uris: Sequence[str]) -> int:
        added = 0
        for chunk in chunked(list(track_uris), 50):
            def attempt(chunk=chunk) -> bool:
                data = self._json(["library", "add", *chunk])
                return True if data is None else data.get("ok", True) is not False
            try:
                self._retry(attempt, attempts=5, delay=2.0, what="library add")
                added += len(chunk)
            except SpotifyError:
                pass
            time.sleep(0.5)
        return added

    def library_contains(self, track_uris: Sequence[str]) -> dict[str, bool]:
        out: dict[str, bool] = {}
        uris = list(track_uris)
        for chunk in chunked(uris, 100):
            data = self._json(["library", "contains", *chunk]) or {}
            contains = (data.get("contains") if isinstance(data, dict) else None) or {}
            out.update({k: bool(v) for k, v in contains.items()})
        for uri in uris:
            out.setdefault(uri, False)
        return out

    def library_page(self, *, limit: int = 50, offset: int = 0) -> dict:
        return self._json(["library", "list", "--limit", str(limit),
                           "--offset", str(offset)]) or {}

    # -- batch mode (one process for many ops, much faster) ----------------- #
    def batch(self, ops: Sequence[dict], *, stop_on_error: bool = False) -> list[dict]:
        manifest = json.dumps({"stop_on_error": stop_on_error, "ops": list(ops)})
        raw = self._run(["library", "batch"], stdin=manifest,
                        timeout=max(self.timeout, 60 + 5 * len(ops)))
        results = []
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not payload.get("summary"):
                results.append(payload)
        return results
