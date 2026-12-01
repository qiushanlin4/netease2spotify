"""NetEase credential acquisition.

Three supported sources, in order of precedence used by :func:`resolve`:

1. ``--cookie`` / ``N2S_COOKIE``   raw cookie header pasted by the user
2. ``--from-client``                import cookies from a logged-in NetEase
                                    desktop client on this machine (Windows)
3. QR login                         scan once with the phone app

Everything ends up as a plain ``dict`` of cookie name -> value, of which
``MUSIC_U`` is the only strictly required key.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import unquote

import requests

from ..config import log

def _client_roots() -> list[Path]:
    """Directories that may hold the NetEase client's CEF profiles.

    The CEF folder name carries the build number (``webapp91x64``,
    ``webapp93x64``, …), so callers scan one level down instead of
    hard-coding it.
    """
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    candidates = [
        local / "Netease" / "CloudMusic",
        local / "Netease",
        Path(r"C:\Program Files (x86)\Netease\CloudMusic"),
        Path(r"C:\Program Files\Netease\CloudMusic"),
    ]
    return [c for c in candidates if c.exists()]
API = "https://music.163.com"

#: Cookies worth persisting — everything else the client sends is noise.
KEEP_KEYS = ("MUSIC_U", "MUSIC_A_T", "MUSIC_R_T", "__csrf", "os", "appver",
             "deviceId", "channel", "NMTID", "_ntes_nuid", "osver", "buildver")


class AuthError(RuntimeError):
    """Raised when no usable NetEase session could be established."""


# --------------------------------------------------------------------------- #
# 1. raw cookie header
# --------------------------------------------------------------------------- #
def parse_cookie_header(raw: str) -> dict[str, str]:
    jar: dict[str, str] = {}
    for part in raw.replace("\n", ";").split(";"):
        if "=" not in part:
            continue
        name, _, value = part.partition("=")
        name, value = name.strip(), value.strip()
        if name:
            jar[name] = value
    if "MUSIC_U" not in jar:
        raise AuthError("cookie header has no MUSIC_U — that is the session key")
    return jar


def from_env() -> dict[str, str] | None:
    raw = os.environ.get("N2S_COOKIE")
    return parse_cookie_header(raw) if raw else None


# --------------------------------------------------------------------------- #
# 2. local desktop client (Windows, DPAPI-wrapped AES-GCM key)
# --------------------------------------------------------------------------- #
def _dpapi_unprotect(data: bytes) -> bytes:
    import ctypes
    import ctypes.wintypes as wt

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def make(data: bytes) -> "DATA_BLOB":
        buf = ctypes.create_string_buffer(data, len(data))
        return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    blob_in, blob_out = make(data), DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise AuthError(f"CryptUnprotectData failed (win error {ctypes.windll.kernel32.GetLastError()})")
    return ctypes.string_at(blob_out.pbData, blob_out.cbData)


def _aesgcm_decrypt(master: bytes, payload: bytes) -> bytes | None:
    """Chrome/CEF 'v10'/'v11' cookie: 3-byte prefix, 12-byte nonce, body||tag."""
    if payload[:3] not in (b"v10", b"v11"):
        return None
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce, body = payload[3:15], payload[15:]
    return AESGCM(master).decrypt(nonce, body, None)


def _candidate_profiles(root: Path) -> Iterable[Path]:
    """Every CEF profile dir that carries both a Cookies DB and a LocalPrefs."""
    if not root.exists():
        return []
    seen: dict[Path, None] = {}
    for pattern in ("*/Cookies", "*/*/Cookies"):
        for db in sorted(root.glob(pattern)):
            parent = db.parent
            if parent in seen:
                continue
            if (parent / "LocalPrefs.json").exists():
                seen[parent] = None
    return list(seen)


def from_desktop_client(root: Path | None = None) -> dict[str, str]:
    """Read MUSIC_U out of the official client's CEF cookie store.

    The client encrypts cookies with AES-256-GCM under a master key that is
    itself DPAPI-protected (per Windows user), stored in LocalPrefs.json.
    Cookies are copied to a temp file first — the live DB is usually locked.
    """
    if sys.platform != "win32":
        raise AuthError("--from-client needs Windows (DPAPI + CEF cookie store)")

    if root is not None:
        bases = [Path(root).expanduser()]
    else:
        custom = os.environ.get("N2S_CLIENT_ROOT")
        bases = [Path(custom).expanduser()] if custom else _client_roots()
    if not bases:
        raise AuthError("NetEase Cloud Music is not installed (no client directory found)")

    profiles: list[Path] = []
    for base in bases:
        profiles.extend(_candidate_profiles(base))
    if not profiles:
        raise AuthError("no CEF profile with Cookies + LocalPrefs.json under "
                        + ", ".join(str(b) for b in bases))

    last_error: Exception | None = None
    for profile in profiles:
        try:
            prefs = json.loads((profile / "LocalPrefs.json").read_text(encoding="utf-8"))
            blob = base64.b64decode(prefs["os_crypt"]["encrypted_key"])
            if not blob.startswith(b"DPAPI"):
                raise AuthError(f"{profile.name}: unexpected key prefix {blob[:5]!r}")
            master = _dpapi_unprotect(blob[5:])
        except Exception as exc:  # noqa: BLE001 — try the next profile
            last_error = exc
            continue

        tmp = profile / "Cookies.n2s-copy"
        try:
            src = sqlite3.connect(f"file:{profile / 'Cookies'}?mode=ro&immutable=1", uri=True)
            dst = sqlite3.connect(tmp)
            src.backup(dst)
            rows = list(dst.execute("select host_key,name,encrypted_value,value from cookies"))
            src.close()
            dst.close()
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            continue
        finally:
            tmp.unlink(missing_ok=True)

        jar: dict[str, str] = {}
        for host, name, encrypted, plain in rows:
            if "music.163.com" not in (host or ""):
                continue
            value = plain or ""
            if encrypted:
                try:
                    decrypted = _aesgcm_decrypt(master, encrypted)
                    if decrypted:
                        value = decrypted.decode("utf-8", "replace")
                except Exception:  # noqa: BLE001 — undecryptable row, skip it
                    continue
            if value:
                jar[name] = value
        if "MUSIC_U" in jar:
            return {k: jar[k] for k in KEEP_KEYS if k in jar}
        last_error = AuthError(f"{profile.name}: cookie store has no MUSIC_U (client not logged in?)")

    raise AuthError(str(last_error) if last_error else "no MUSIC_U found")


# --------------------------------------------------------------------------- #
# 3. QR login
# --------------------------------------------------------------------------- #
def _render_qr(text: str) -> str | None:
    """ASCII QR when the optional ``qrcode`` package is installed."""
    try:
        import qrcode  # type: ignore
    except ImportError:
        return None
    qr = qrcode.QRCode(border=1, box_size=1)
    qr.add_data(text)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    lines = []
    for row in matrix:
        lines.append("".join("██" if cell else "  " for cell in row))
    return "\n".join(lines)


def qr_login(session: requests.Session, *, timeout: float = 240.0,
             poll: float = 2.0) -> dict[str, str]:
    """Interactive QR login; returns the same cookie dict shape as the rest."""
    unikey_resp = session.get(f"{API}/api/login/qrcode/unikey",
                              params={"type": 1, "csrf_token": ""}, timeout=20)
    key = unikey_resp.json().get("unikey")
    if not key:
        raise AuthError(f"qrcode unikey request failed: {unikey_resp.text[:200]}")

    url = f"{API}/login?codekey={key}"
    art = _render_qr(url)
    log("Scan with the NetEase Cloud Music app -> Discover -> Scan:")
    log(art if art else f"  (install `qrcode` for an in-terminal QR) open manually: {url}")
    log(f"waiting up to {int(timeout)}s ...")

    deadline = time.time() + timeout
    last_code = None
    while time.time() < deadline:
        resp = session.get(f"{API}/api/login/qrcode/client/login",
                           params={"key": key, "type": 1}, timeout=20).json()
        code = resp.get("code")
        if code != last_code:
            log({800: "  QR expired", 801: "  waiting for scan…",
                 802: "  scanned, confirm on phone…", 803: "  authorized"}.get(code, f"  code {code}"))
            last_code = code
        if code == 803:
            jar = {k: v for k, v in session.cookies.get_dict().items() if k in KEEP_KEYS}
            if "MUSIC_U" not in jar:
                raise AuthError("authorized but MUSIC_U missing from cookie jar")
            return jar
        if code == 800:
            raise AuthError("QR code expired before it was scanned")
        time.sleep(poll)
    raise AuthError("QR login timed out")


# --------------------------------------------------------------------------- #
# public
# --------------------------------------------------------------------------- #
def make_session(cookies: dict[str, str]) -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
        "Referer": f"{API}/",
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items() if v),
    })
    return session


def load_saved(path: Path) -> dict[str, str]:
    """Previously cached cookies, or ``{}`` when absent/unreadable."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cookies = raw.get("cookies") if isinstance(raw, dict) else None
    return {k: str(v) for k, v in cookies.items()} if isinstance(cookies, dict) else {}


def save(path: Path, cookies: dict[str, str], **extra) -> None:
    """Persist cookies so later commands need no flags. Treat as a secret."""
    payload = {**extra, "cookies": dict(cookies)}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(payload, indent=1), encoding="utf-8")


def resolve(*, cookie: str | None = None, from_client: bool = False,
            client_root: Path | None = None, use_qr: bool = False,
            saved: Path | None = None,
            login: Callable[[requests.Session], dict[str, str]] = qr_login) -> dict[str, str]:
    """Produce a usable cookie dict from whichever source is available.

    Precedence: explicit ``--cookie`` / ``N2S_COOKIE``, then the cached file
    written by an earlier run, then the desktop client, then QR login. The
    cached file sits above the client because it costs nothing to check and
    keeps working on machines where the client was since uninstalled.
    """
    if cookie:
        return parse_cookie_header(unquote(cookie))
    env = from_env()
    if env:
        return env
    if saved is not None:
        cached = load_saved(saved)
        if cached.get("MUSIC_U"):
            return cached
    if from_client:
        return from_desktop_client(client_root)
    if use_qr:
        return login(make_session({}))
    raise AuthError("no credentials: pass --cookie, --from-client or --qr")
