#!/usr/bin/env python3
"""Download individual YouTube videos and Shorts you have permission to save.

Ubuntu setup (run once in the folder containing this file):
    sudo apt install python3-venv ffmpeg
    python3 -m venv .venv
    .venv/bin/python -m pip install -U "yt-dlp[default]"

Use Node.js 22+ or Deno 2.3+ on PATH for full YouTube support.
Run interactively:
    .venv/bin/python youtube_downloader.py
Or pass one or more quoted links:
    .venv/bin/python youtube_downloader.py -q 720 "URL1" "URL2"
    .venv/bin/python youtube_downloader.py -o ~/Videos "URL"

Run the pip command again to update yt-dlp if YouTube changes.
"""

import argparse
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

QUALITIES = ("best", "2160", "1440", "1080", "720", "480", "360", "240", "144")


def video_url(raw):
    """Keep only the video ID, dropping playlist and sharing parameters."""
    raw = raw.strip().strip("'\"")
    parts = urlsplit(raw if "://" in raw else "https://" + raw)
    host = parts.hostname or ""
    path = parts.path.strip("/").split("/")
    video_id = ""
    if host in {"youtu.be", "www.youtu.be"} and len(path) == 1:
        video_id = path[0]
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        if path == ["watch"]:
            video_id = parse_qs(parts.query).get("v", [""])[0]
        elif len(path) == 2 and path[0] in {"shorts", "embed", "live", "v"}:
            video_id = path[1]
    if parts.scheme not in {"http", "https"} or not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
        raise ValueError("Use a YouTube video, Shorts or youtu.be link.")
    return f"https://www.youtube.com/watch?v={video_id}"


def options(folder, quality):
    # Sort by the shorter side so a 1080x1920 Short counts as 1080p.
    resolution = "res" if quality == "best" else f"res:{quality}"
    merge = bool(shutil.which("ffmpeg"))
    if not merge:
        print("FFmpeg missing. Trying a single file with audio at the available quality.",
              file=sys.stderr)
    runtimes = {name: {} for name in ("deno", "node") if shutil.which(name)}
    if not runtimes:
        print("For full YouTube support, install Node.js 22+ or Deno 2.3+.",
              file=sys.stderr)
    return {
        "js_runtimes": runtimes,
        "format": "bv*+ba/b" if merge else "b",
        "format_sort": [resolution, "ext:mp4:m4a"],
        "merge_output_format": "mp4/mkv",
        "paths": {"home": str(folder)},
        "outtmpl": "%(title).150B [%(id)s].%(ext)s",
        "noplaylist": True,
        "overwrites": False,
        "continuedl": True,
        "socket_timeout": 30,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Save YouTube videos and Shorts with audio. Only download permitted content.")
    parser.add_argument("urls", nargs="*", help="One or more quoted links. Omit to paste a link.")
    parser.add_argument("-q", "--quality", choices=QUALITIES, type=lambda s: s.lower().removesuffix("p"),
                        help="Preferred resolution, e.g. 720 or 1080p. Default is best available.")
    parser.add_argument("-o", "--output", type=Path, default=Path.home() / "Downloads" / "YouTube",
                        help="Save folder (default ~/Downloads/YouTube)")
    args = parser.parse_args()
    if not args.urls:
        args.urls = [input("Paste a YouTube video or Shorts link: ")]
    try:
        urls = list(dict.fromkeys(video_url(url) for url in args.urls))
    except ValueError as exc:
        parser.error(str(exc))

    try:
        import yt_dlp
    except ImportError:
        print('Install yt-dlp in your environment with python -m pip install -U "yt-dlp[default]"',
              file=sys.stderr)
        return 2

    folder = args.output.expanduser().resolve()
    folder.mkdir(parents=True, exist_ok=True)
    print(f"Save folder: {folder}", flush=True)
    failures = 0
    with yt_dlp.YoutubeDL(options(folder, args.quality or "best")) as downloader:
        for index, url in enumerate(urls, 1):
            print(f"\n[{index}/{len(urls)}] {url}", flush=True)
            try:
                downloader.extract_info(url, download=True)
            except yt_dlp.utils.DownloadError:
                # yt-dlp already printed the error. Continue with the next link.
                failures += 1
    if failures:
        print(f"{failures} of {len(urls)} downloads failed. See messages above.", file=sys.stderr)
        return 1
    print(f"Done. Open {folder}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nCancelled.")
    except OSError as error:
        sys.exit(f"File or network error: {error}")

