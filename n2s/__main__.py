"""Command line entry point: ``python -m n2s <command>``."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .config import Paths, log
from .netease.auth import AuthError, make_session, resolve, save
from .netease.client import NeteaseClient
from .netease.export import export_all, load_tracks, write_side_forms
from .transfer import Transfer, build_report

DESCRIPTION = """\
Migrate NetEase Cloud Music playlists (and Liked Songs) to Spotify.

Typical run:
  python -m n2s whoami --from-client      # check the NetEase session
  python -m n2s export                    # dump everything to JSON
  python -m n2s match                     # resolve tracks on Spotify
  python -m n2s import                    # create the playlists
  python -m n2s report                    # markdown summary
"""


def _paths(args: argparse.Namespace) -> Paths:
    return Paths(Path(args.home).expanduser()) if getattr(args, "home", None) else Paths()


def _session(args: argparse.Namespace):
    paths = _paths(args)
    cookies = resolve(cookie=getattr(args, "cookie", None),
                      from_client=getattr(args, "from_client", False),
                      client_root=Path(args.client_root).expanduser()
                      if getattr(args, "client_root", None) else None,
                      use_qr=getattr(args, "qr", False),
                      saved=paths.credentials)
    return NeteaseClient(make_session(cookies), cookies=cookies)


def _backend(args: argparse.Namespace):
    if getattr(args, "backend", "desktop") == "web":
        from .spotify.web import WebApi
        return WebApi(getattr(args, "client_id", None), paths=_paths(args))
    from .spotify.cli import DesktopCli
    backend = DesktopCli(getattr(args, "cli", None), verbose=getattr(args, "verbose", False))
    backend.ensure_app()
    backend.check()
    return backend


def _matcher(args: argparse.Namespace, backend):
    from .match import Matcher
    return Matcher(lambda q, n: backend.search_track(q, limit=n), paths=_paths(args),
                   threshold=args.threshold, workers=args.workers, verbose=args.verbose,
                   allow_covers=getattr(args, "allow_covers", False))


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_whoami(args: argparse.Namespace) -> int:
    paths = _paths(args)
    client = _session(args)
    uid, nickname = client.account()
    playlists = client.playlists(uid)
    liked = [p for p in playlists if p.is_liked]
    log(f"NetEase account: {nickname} (uid {uid})")
    log(f"playlists: {len(playlists)}, liked-songs lists: {len(liked)}")
    log(f"tracks across playlists: {sum(p.track_count for p in playlists)}")
    log(f"state dir: {paths.root}")
    if not args.no_save_cookies:
        save(paths.credentials, client.cookies, uid=uid, nickname=nickname)
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    paths = _paths(args)
    client = _session(args)
    uid, nickname = client.account()
    log(f"exporting {nickname} (uid {uid}) -> {paths.export_dir}")
    entries = export_all(client, uid, paths,
                         include_liked=not args.no_liked,
                         skip_empty=not args.keep_empty)
    if args.csv or args.txt:
        write_side_forms(paths,
                         csv_dir=paths.root / "csv" if args.csv else None,
                         txt_dir=paths.root / "txt" if args.txt else None)
    log(f"done: {len(entries)} playlists")
    return 0


def cmd_match(args: argparse.Namespace) -> int:
    paths = _paths(args)
    backend = _backend(args)
    matcher = _matcher(args, backend)
    tracks = load_tracks(paths)
    if not tracks:
        log("no exported tracks: run `export` first")
        return 1
    log(f"unique source tracks: {len(tracks)}")
    if args.limit:
        tracks = tracks[:args.limit]
    matcher.resolve_all(tracks)
    log(f"cache: {len(matcher)} entries, {matcher.hits} matched")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    paths = _paths(args)
    backend = _backend(args)
    matcher = _matcher(args, backend)
    matcher.resolve_all(load_tracks(paths), progress=args.verbose)
    transfer = Transfer(backend, matcher, paths=paths,
                        description=args.description, public=args.public,
                        dry_run=args.dry_run)
    results = transfer.run(include_liked=not args.no_liked,
                           only=[int(x) for x in args.only] if args.only else None,
                           force=args.force)
    report_path = build_report(paths, results, matcher)
    done = [r for r in results if r.spotify_uri]
    log(f"imported {len(done)}/{len(results)} playlists")
    log(f"report: {report_path}")
    if paths.unmatched.exists():
        log(f"unmatched list: {paths.unmatched}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    paths = _paths(args)
    from .transfer import PlaylistResult
    state = paths.transfer_state
    if not state.exists():
        log("nothing to report yet")
        return 1
    import json
    raw = json.loads(state.read_text(encoding="utf-8"))
    entries = raw.get("playlists", raw)
    results = [PlaylistResult.from_dict(v) for v in entries.values()]
    matcher = _matcher(args, _backend(args))
    path = build_report(paths, results, matcher)
    log(path.read_text(encoding="utf-8"))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    paths = _paths(args)
    backend = _backend(args)
    matcher = _matcher(args, backend)
    transfer = Transfer(backend, matcher, paths=paths)
    report = transfer.verify(sample=args.sample)
    log(f"checked {report['checked']} tracks, missing {len(report['missing'])}")
    return 0 if report["ok"] else 2


def cmd_spotify_login(args: argparse.Namespace) -> int:
    from .spotify.web import interactive_login
    token = interactive_login(args.client_id, paths=_paths(args))
    log(f"token stored, scopes: {token.get('scope', '')}")
    return 0


def cmd_all(args: argparse.Namespace) -> int:
    for step in (cmd_export, cmd_match, cmd_import, cmd_report):
        if step(args) != 0:
            return 1
    return 0


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="n2s", description=DESCRIPTION,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"n2s {__version__}")
    parser.add_argument("--home", help="state directory (default: per-user app data)")
    parser.add_argument("--cookie", help="raw NetEase cookie header (or env N2S_COOKIE)")
    parser.add_argument("--from-client", action="store_true",
                        help="read cookies from the logged-in NetEase desktop client (Windows)")
    parser.add_argument("--client-root", help="override the NetEase client directory")
    parser.add_argument("--qr", action="store_true", help="log in by scanning a QR code")
    parser.add_argument("--backend", choices=("desktop", "web"), default=None,
                        help="Spotify backend (default: desktop)")
    parser.add_argument("--cli", help="path to spotify_cli")
    parser.add_argument("--client-id", help="Spotify app client id (web backend)")
    parser.add_argument("--threshold", type=float, default=0.62,
                        help="match acceptance score (default 0.62)")
    parser.add_argument("--workers", type=int, default=8, help="parallel searches")
    parser.add_argument("--allow-covers", action="store_true",
                        help="accept same-title tracks by a different artist "
                             "(covers, re-uploads, remixes credited elsewhere)")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--dry-run", action="store_true",
                        help="resolve and plan, write nothing to Spotify")

    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("whoami", help="show the NetEase account and playlist count")
    p.add_argument("--no-save-cookies", action="store_true")
    p.set_defaults(func=cmd_whoami)

    p = sub.add_parser("export", help="dump playlists to JSON")
    p.add_argument("--no-liked", action="store_true", help="skip Liked Songs")
    p.add_argument("--keep-empty", action="store_true", help="keep empty playlists")
    p.add_argument("--csv", action="store_true", help="also write CSV for TuneMyMusic")
    p.add_argument("--txt", action="store_true", help="also write 'artist - title' txt")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("match", help="resolve exported tracks to Spotify URIs")
    p.add_argument("--limit", type=int, default=0, help="stop after N tracks (smoke test)")
    p.set_defaults(func=cmd_match)

    p = sub.add_parser("import", help="create playlists on Spotify")
    p.add_argument("--only", nargs="*", help="playlist ids to import")
    p.add_argument("--force", action="store_true", help="re-import already handled playlists")
    p.add_argument("--no-liked", action="store_true", help="skip Liked Songs")
    p.add_argument("--description", default="Imported from NetEase Cloud Music")
    p.add_argument("--public", action="store_true")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("all", help="export + match + import + report")
    p.add_argument("--no-liked", action="store_true")
    p.add_argument("--csv", action="store_true")
    p.add_argument("--txt", action="store_true")
    p.add_argument("--keep-empty", action="store_true")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--only", nargs="*")
    p.add_argument("--force", action="store_true")
    p.add_argument("--description", default="Imported from NetEase Cloud Music")
    p.add_argument("--public", action="store_true")
    p.set_defaults(func=cmd_all)

    p = sub.add_parser("report", help="write the markdown summary")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("verify", help="spot-check imported playlists")
    p.add_argument("--sample", type=int, default=10)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("spotify-login", help="OAuth login for the web backend")
    p.add_argument("--client-id", required=True)
    p.set_defaults(func=cmd_spotify_login)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "backend", None):
        args.backend = os.environ.get("N2S_BACKEND", "desktop")
    if args.backend == "desktop":
        # Keep the CLI flag meaningful for subcommands that never touch Spotify.
        if not hasattr(args, "cli"):
            args.cli = None
    try:
        return args.func(args)
    except AuthError as exc:
        log(f"auth error: {exc}")
        return 3
    except KeyboardInterrupt:
        log("interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001 — top-level guard, shows a clean message
        if os.environ.get("N2S_TRACEBACK"):
            raise
        log(f"error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
