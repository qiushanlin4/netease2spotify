# Contributing

Thanks for looking. This is a small tool with an unusually specific job, so the
bar is "does it make a real migration more likely to finish correctly".

## Setup

```bash
python -m venv .venv
. .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev,all]"
python -m pytest
```

Tests must pass offline. Anything that talks to NetEase or Spotify belongs
behind a fake: see `tests/test_netease.py` (a `FakeSession` replaying canned
API payloads) and `tests/test_transfer.py` (a `StubBackend` implementing the
`n2s.spotify.base.Backend` protocol). No test may require network access,
credentials, or a running desktop client.

## Layout

```
n2s/config.py         paths, atomic JSON IO, filename sanitising
n2s/netease/auth.py   cookie acquisition: header / desktop client / QR
n2s/netease/client.py Web API wrapper with retries and rate-limit back-off
n2s/netease/export.py playlists -> per-playlist JSON + index + side formats
n2s/match.py          fuzzy track matcher (the interesting part)
n2s/spotify/base.py   Backend protocol shared by both backends
n2s/spotify/cli.py    desktop client CLI backend
n2s/spotify/web.py    Spotify Web API backend (OAuth PKCE)
n2s/transfer.py       orchestration: export -> match -> import -> report
n2s/__main__.py       argparse CLI
```

## Rules that matter

**Resumability is a feature, not a nicety.** Any phase that can run for longer
than a minute must persist progress before it continues, and re-running it must
be idempotent. Never rewrite `export_index.json` in a way that drops a playlist
that failed for a transient reason — keep the previous file.

**No silent data loss.** A track that could not be matched, or a playlist that
could not be fetched, ends up in a report file. Losing tracks quietly is worse
than a long `unmatched.txt`.

**Keep the matcher explainable.** No embeddings, no opaque model calls. If you
change scoring, back it up with a test that states the behaviour in plain
language (`tests/test_match.py`).

**Both backends must stay swappable.** Everything above `spotify/` talks to the
`Backend` protocol only. A fix that only works for the desktop CLI belongs in
`spotify/cli.py`.

**CJK and Latin names score differently, on purpose.** Character-level
similarity collapses on transliterations (周杰伦 / 周杰倫) and mismatched
scripts (陈奕迅 / Eason Chan). Treat any change to `_is_latin` or the artist
veto as behaviourally risky and cover it with a test.

## Style

- Standard library plus `requests`. Optional extras stay optional and are
  imported lazily, so the desktop path needs nothing beyond `requests`.
- Type hints on public functions; `from __future__ import annotations` at the
  top of every module.
- Comments explain *why*. The code already says what.
- Writes go through `config.write_json` (temp file + replace), so an interrupted
  run cannot leave a half-written state file.

## Submitting

Open an issue describing the failure mode first when it is a behaviour change:
which account shape, which phase, what the log said. A pull request without a
failing case is hard to evaluate for a tool this stateful.
