"""Spotify Web API backend (OAuth 2.0 + PKCE, no client secret).

Use this when there is no desktop client — servers, containers, CI. Create a
free app at https://developer.spotify.com/dashboard, add
``http://127.0.0.1:8888/callback`` as a redirect URI, then:

    python -m n2s spotify-login --client-id <id>

The token cache lives next to the rest of the state, and the redirect is
handled by a throwaway loopback listener so nothing needs to be copy-pasted.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Sequence

import requests

from ..config import Paths, read_json, write_json
from .base import SpotifyError, SpotifyPlaylist, SpotifyTrack, chunked

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
DEFAULT_REDIRECT = "http://127.0.0.1:8888/callback"
SCOPES = ("playlist-modify-private playlist-modify-public "
          "user-library-modify user-library-read user-read-private")


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


class _CodeCatcher(http.server.HTTPServer):
    """One-shot loopback listener for the OAuth redirect."""

    code: str | None = None
    error: str | None = None


def _make_handler(server: _CodeCatcher):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — stdlib naming
            params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in params:
                server.code = params["code"][0]
                body = b"<h2>Authorized. You can close this tab.</h2>"
            else:
                server.error = params.get("error", ["unknown"])[0]
                body = b"<h2>Authorization failed.</h2>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # silence
            pass

    return Handler


def interactive_login(client_id: str, *, redirect: str = DEFAULT_REDIRECT,
                      paths: Paths | None = None, timeout: float = 300.0) -> dict:
    """Run the PKCE flow in a browser and persist the token bundle."""
    paths = paths or Paths()
    verifier, challenge = _pkce_pair()
    port = urllib.parse.urlparse(redirect).port or 8888
    server = _CodeCatcher(("127.0.0.1", port), _make_handler(None))

    query = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect,
        "scope": SCOPES,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": secrets.token_urlsafe(16),
    }
    url = f"{AUTH_URL}?{urllib.parse.urlencode(query)}"
    print(f"open this URL if the browser does not start:\n{url}\n")
    webbrowser.open(url)

    deadline = time.time() + timeout
    while server.code is None and server.error is None and time.time() < deadline:
        server.handle_request()
    server.server_close()
    if server.error:
        raise SpotifyError(f"authorization denied: {server.error}")
    if not server.code:
        raise SpotifyError("authorization timed out")

    resp = requests.post(TOKEN_URL, timeout=30, data={
        "grant_type": "authorization_code",
        "code": server.code,
        "redirect_uri": redirect,
        "client_id": client_id,
        "code_verifier": verifier,
    })
    if resp.status_code != 200:
        raise SpotifyError(f"token exchange failed: {resp.status_code} {resp.text[:200]}")
    token = resp.json()
    token["client_id"] = client_id
    token["obtained_at"] = int(time.time())
    write_json(paths.root / "spotify_token.json", token)
    return token


class WebApi:
    """Implements :class:`n2s.spotify.base.Backend` over the Web API."""

    name = "web-api"

    def __init__(self, client_id: str | None = None, *, paths: Paths | None = None,
                 token_file: Path | None = None):
        self.paths = paths or Paths()
        self.token_file = token_file or (self.paths.root / "spotify_token.json")
        self.token = read_json(self.token_file, {}) or {}
        self.client_id = client_id or self.token.get("client_id") or os.environ.get("SPOTIFY_CLIENT_ID")
        if not self.token.get("refresh_token"):
            raise SpotifyError(f"no Spotify token at {self.token_file}; run: "
                               "python -m n2s spotify-login --client-id <id>")
        self.user_id: str | None = None

    # -- auth -------------------------------------------------------------- #
    def _refresh(self) -> None:
        resp = requests.post(TOKEN_URL, timeout=30, data={
            "grant_type": "refresh_token",
            "refresh_token": self.token["refresh_token"],
            "client_id": self.client_id,
        })
        if resp.status_code != 200:
            raise SpotifyError(f"token refresh failed: {resp.status_code} {resp.text[:200]}")
        data = resp.json()
        self.token.update(data)
        self.token["obtained_at"] = int(time.time())
        write_json(self.token_file, self.token)

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        if "json" not in kwargs and "params" not in kwargs:
            kwargs["params"] = {}
        for attempt in range(3):
            headers = {"Authorization": f"Bearer {self.token.get('access_token', '')}"}
            resp = requests.request(method, f"{API}{path}", headers=headers,
                                    timeout=45, **kwargs)
            if resp.status_code == 401 and attempt == 0:
                self._refresh()
                continue
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", "2"))
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                raise SpotifyError(f"{method} {path} -> {resp.status_code} {resp.text[:200]}")
            return resp.json() if resp.content else {}
        raise SpotifyError(f"{method} {path} kept failing")

    # -- Backend API ------------------------------------------------------- #
    def check(self) -> str:
        me = self.me()
        return f"logged in as {me.get('display_name') or me.get('id')} ({me.get('product')})"

    def me(self) -> dict:
        data = self._request("GET", "/me")
        self.user_id = data.get("id")
        return data

    def search_track(self, query: str, limit: int = 5) -> list[SpotifyTrack]:
        data = self._request("GET", "/search",
                             params={"q": query, "type": "track", "limit": limit})
        out = []
        for item in ((data.get("tracks") or {}).get("items") or []):
            if not item or not item.get("uri"):
                continue
            out.append(SpotifyTrack(
                uri=item["uri"], name=item.get("name", ""),
                artists=[a.get("name", "") for a in item.get("artists") or []],
                album=(item.get("album") or {}).get("name", ""),
                duration=int((item.get("duration_ms") or 0) // 1000),
            ))
        return out

    def create_playlist(self, name: str, description: str = "",
                        *, public: bool = False) -> SpotifyPlaylist:
        if not self.user_id:
            self.me()
        data = self._request("POST", f"/users/{self.user_id}/playlists", json={
            "name": name or "Imported playlist",
            "description": description,
            "public": public,
        })
        return SpotifyPlaylist(uri=data["uri"], name=data.get("name", name))

    def add_to_playlist(self, playlist_uri: str, track_uris: Sequence[str]) -> int:
        playlist_id = playlist_uri.rsplit(":", 1)[-1]
        added = 0
        for chunk in chunked(list(track_uris), 100):
            self._request("POST", f"/playlists/{playlist_id}/tracks",
                          json={"uris": list(chunk)})
            added += len(chunk)
            time.sleep(0.25)
        return added

    def save_to_library(self, track_uris: Sequence[str]) -> int:
        added = 0
        for chunk in chunked(list(track_uris), 50):
            self._request("PUT", "/me/tracks", json={"ids": [u.rsplit(":", 1)[-1] for u in chunk]})
            added += len(chunk)
            time.sleep(0.25)
        return added

    def library_contains(self, track_uris: Sequence[str]) -> dict[str, bool]:
        uris = list(track_uris)
        out: dict[str, bool] = {}
        for chunk in chunked(uris, 50):
            ids = [u.rsplit(":", 1)[-1] for u in chunk]
            data = self._request("GET", "/me/tracks/contains", params={"ids": ",".join(ids)})
            for uri, flag in zip(chunk, data):
                out[uri] = bool(flag)
        return out
