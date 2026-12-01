"""netease2spotify — migrate NetEase Cloud Music playlists to Spotify.

Public entry points are the small modules under this package:

    netease.auth      NetEase credentials / cookie handling
    netease.client    NetEase Web API wrapper
    netease.export    playlist -> tracks -> JSON on disk
    spotify.cli       wrapper around the Spotify desktop client CLI
    match             fuzzy track matcher (NetEase track -> Spotify URI)
    transfer          orchestration: export -> match -> import
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
