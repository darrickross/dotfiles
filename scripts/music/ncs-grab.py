#!/usr/bin/env python3
"""
Download an NCS track from a YouTube / YouTube Music URL, tag it, and file it
in Plex music layout:  <dest>/<Artist>/<Album>/01 - <Title>.mp3

Steps: yt-dlp reads the video description -> find the ncs.io link -> parse
the track page's JSON-LD (title, artists, date, ISRC, genre, mp3 + cover URL)
-> download both -> write ID3 tags with the cover embedded.

No NCS login is needed: the mp3 and 1000px cover are public. A direct
ncs.io track URL is also accepted in place of a YouTube URL.
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from mutagen.id3 import APIC, ID3, TCON, TDRC, TIT2, TALB, TPE1, TPE2, TPUB, TRCK, TSRC

UA = {"User-Agent": "Mozilla/5.0 (ncs-grab)"}
NCS_LINK_RE = re.compile(r"https?://ncs\.io/(?!api/|artist/|free-music)[A-Za-z0-9_-]+")
JSON_LD_RE = re.compile(
    r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S
)


VERBOSE = False


def vlog(msg: str) -> None:
    """Print a trace line to stderr when --verbose is set."""
    if VERBOSE:
        print(f"[verbose] {msg}", file=sys.stderr)


class _LoggingRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        vlog(f"  -> {code} redirect to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_LoggingRedirects)


def fetch(url: str) -> tuple[bytes, str]:
    """GET url (following redirects); returns (body, final_url)."""
    vlog(f"GET {url}")
    req = urllib.request.Request(url, headers=UA)
    with _OPENER.open(req, timeout=30) as resp:
        body = resp.read()
        vlog(f"  <- {resp.status} {len(body)} bytes from {resp.geturl()}")
        return body, resp.geturl()


def youtube_id(url: str) -> str:
    """Video ID from a youtube.com / music.youtube.com / youtu.be URL."""
    parsed = urlparse(url)
    if parsed.hostname == "youtu.be":
        return parsed.path.lstrip("/")
    ids = parse_qs(parsed.query).get("v")
    if not ids:
        sys.exit(f"error: no video ID in {url}")
    return ids[0]


def ncs_url_from_youtube(url: str) -> str:
    vid = youtube_id(url)
    cmd = ["yt-dlp", "-j", "--skip-download", f"https://www.youtube.com/watch?v={vid}"]
    vlog(f"RUN {' '.join(cmd)}")
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"error: yt-dlp failed:\n{out.stderr.strip()}")
    description = json.loads(out.stdout).get("description") or ""
    match = NCS_LINK_RE.search(description)
    if not match:
        sys.exit("error: no ncs.io link in the video description")
    return match.group(0)


def parse_track(page: str) -> dict:
    """Extract track info from the page's JSON-LD graph."""
    graph = []
    for block in JSON_LD_RE.findall(page):
        data = json.loads(block)
        graph += data.get("@graph", [data])

    # The page also lists variants (e.g. "#slowed"); the main recording is
    # the one whose @id has no fragment.
    main = next(
        (
            n
            for n in graph
            if n.get("@type") == "MusicRecording" and "#" not in n.get("@id", "#")
        ),
        None,
    )
    if main is None:
        sys.exit("error: no MusicRecording found in the NCS page")

    genre = ""
    for node in graph:
        if node.get("@type") == "BreadcrumbList":
            items = node["itemListElement"]
            if len(items) >= 3:
                genre = items[1]["name"]

    artists = main["byArtist"]
    if isinstance(artists, dict):
        artists = [artists]
    return {
        "title": main["name"],
        "artists": [a["name"] for a in artists],
        "date": main.get("datePublished", ""),
        "isrc": main.get("isrcCode", ""),
        "label": main.get("recordLabel", {}).get("name", ""),
        "genre": genre,
        "mp3": main["audio"]["contentUrl"],
        "cover": main["image"],
    }


def safe(name: str) -> str:
    """Make a string safe as a single path component."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name or "_"


def tag(path: Path, info: dict, cover: bytes) -> None:
    tags = ID3()
    tags.add(TIT2(encoding=3, text=info["title"]))
    tags.add(TPE1(encoding=3, text=", ".join(info["artists"])))
    # Plex groups albums by album artist; use the lead artist so the whole
    # collaboration doesn't become its own artist folder.
    tags.add(TPE2(encoding=3, text=info["artists"][0]))
    tags.add(TALB(encoding=3, text=info["title"]))  # single: album = title
    tags.add(TRCK(encoding=3, text="1/1"))
    if info["date"]:
        tags.add(TDRC(encoding=3, text=info["date"]))
    if info["genre"]:
        tags.add(TCON(encoding=3, text=info["genre"]))
    if info["isrc"]:
        tags.add(TSRC(encoding=3, text=info["isrc"]))
    if info["label"]:
        tags.add(TPUB(encoding=3, text=info["label"]))
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
    tags.save(path, v2_version=3)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("url", help="YouTube / YouTube Music URL, or an ncs.io track URL")
    ap.add_argument(
        "--dest",
        type=Path,
        default=Path.home() / "Music",
        help="Plex music library root (default: ~/Music)",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="show what would be written, download nothing"
    )
    ap.add_argument(
        "--verbose", "-v", action="store_true", help="log every URL fetched (to stderr)"
    )
    args = ap.parse_args()
    global VERBOSE
    VERBOSE = args.verbose

    host = urlparse(args.url).hostname or ""
    ncs_url = args.url if host.endswith("ncs.io") else ncs_url_from_youtube(args.url)
    print(f"NCS page: {ncs_url}")

    body, final_url = fetch(ncs_url)  # follows redirect to canonical slug
    info = parse_track(body.decode("utf-8", "replace"))

    folder = args.dest / safe(info["artists"][0]) / safe(info["title"])
    target = folder / f"01 - {safe(info['title'])}.mp3"
    print(f"Target:   {target}")
    print(f"    Track:        {info['title']}")
    print(f"    Artist:       {', '.join(info['artists'])}")
    print(f"    Album:        {info['title']}")
    print(f"    Album Artist: {info['artists'][0]}")
    print(f"    Genres:       {info['genre']}")
    print(f"    Year:         {info['date']}")
    print(f"    ISRC:         {info['isrc']}")
    print(f"    Label:        {info['label']}")
    print(f"    MP3 Link:     {info['mp3']}")
    print(f"    Photo Link:   {info['cover']}")
    if args.dry_run:
        return
    if target.exists():
        sys.exit("error: target already exists, not overwriting")

    audio, _ = fetch(info["mp3"])
    cover, _ = fetch(info["cover"])
    folder.mkdir(parents=True, exist_ok=True)
    target.write_bytes(audio)
    tag(target, info, cover)
    (folder / "cover.jpg").write_bytes(cover)  # Plex picks this up as album art
    print("Done.")


if __name__ == "__main__":
    main()
