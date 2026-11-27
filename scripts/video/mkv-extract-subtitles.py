#!/usr/bin/env python3
"""
Extract the image-based subtitles (Blu-ray PGS or DVD VobSub) from .mkv files
and OCR them to a text transcript, so dialogue can be searched to identify an episode.

Pipeline per file:
  mkvmerge -J          pick the subtitle track (default: first non-forced English one)
  ffmpeg -c:s copy     pull that track out (optionally only the first N minutes);
                       PGS as a .sup stream, VobSub as .mks then mkvextract to .idx/.sub
  built-in parsers     decode each subtitle bitmap (no Pillow needed)
  tesseract            OCR each bitmap

Output goes to --out-dir (default ./mkv-extract-subtitles), NOT next to the video, so Plex
never picks the OCR'd files up as external subtitles. For a directory input the
relative folder layout is mirrored under --out-dir.

  mkv-extract-subtitles.py episode.mkv --first-minutes 5
  mkv-extract-subtitles.py "Season 07/" --first-minutes 5 --out-dir /tmp/subs
  mkv-extract-subtitles.py "Season 07/" --agent        # JSON Lines summary on stdout

Text subtitle tracks are not supported and are reported as errors. Requires
mkvmerge, mkvextract, ffmpeg and tesseract on PATH.

OCR is imperfect (I/l confusion, odd punctuation); treat the output as search
material, not as a subtitle file to ship.
"""

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PGS_MAGIC = b"PG"
SEG_PDS, SEG_ODS, SEG_PCS, SEG_WDS, SEG_END = 0x14, 0x15, 0x16, 0x17, 0x80
PAD = 12  # white border around each bitmap; tesseract does better with a margin
TAIL_MS = 3000  # assumed display time when a subtitle is never explicitly cleared
VOBSUB_SCALE = 2  # DVD bitmaps are small; tesseract reads them better enlarged


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def is_agent_mode(args: argparse.Namespace) -> bool:
    env = os.environ.get("MKV_TOOLS_AGENT", "").strip().lower()
    return args.agent or env in ("1", "true", "yes")


def fmt_ts(ms: int, sep: str = ".") -> str:
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, milli = divmod(rem, 1000)
    return f"{h}:{m:02d}:{s:02d}{sep}{milli:03d}"


def require_tools() -> None:
    missing = [
        t
        for t in ("mkvmerge", "mkvextract", "ffmpeg", "tesseract")
        if not shutil.which(t)
    ]
    if missing:
        sys.exit(
            f"Missing required tool(s): {', '.join(missing)}. "
            "They are declared in .config/home-manager/home.nix; run hms."
        )


def find_mkvs(paths: list[Path]) -> list[tuple[Path, Path]]:
    """Return (file, relative output stem path) pairs."""
    found = []
    for p in paths:
        if p.is_file():
            found.append((p, Path(p.stem)))
        elif p.is_dir():
            for f in sorted(p.rglob("*.mkv")):
                found.append((f, f.relative_to(p).with_suffix("")))
        else:
            print(f"warning: {p} not found", file=sys.stderr)
    return found


# ---------------------------------------------------------------------------
# Track selection
# ---------------------------------------------------------------------------


def pick_track(path: Path, lang: str, track_id: int | None) -> tuple[int, dict]:
    """Return (subtitle ordinal for ffmpeg -map 0:s:N, track dict)."""
    r = subprocess.run(
        ["mkvmerge", "-J", str(path)], capture_output=True, text=True, check=False
    )
    if r.returncode not in (0, 1):
        raise RuntimeError(f"mkvmerge failed: {r.stderr.strip() or r.stdout.strip()}")
    subs = [t for t in json.loads(r.stdout)["tracks"] if t["type"] == "subtitles"]
    if not subs:
        raise RuntimeError("no subtitle tracks")

    if track_id is not None:
        for ordinal, t in enumerate(subs):
            if t["id"] == track_id:
                return ordinal, t
        raise RuntimeError(f"no subtitle track with id {track_id}")

    def lang_of(t: dict) -> str:
        p = t["properties"]
        return (p.get("language") or p.get("language_ietf") or "").lower()

    candidates = [
        (i, t) for i, t in enumerate(subs) if lang_of(t).startswith(lang.lower())
    ]
    if not candidates:
        have = ", ".join(sorted({lang_of(t) or "und" for t in subs}))
        raise RuntimeError(f"no '{lang}' subtitle track (have: {have})")
    # Prefer a full track over a forced-only one.
    candidates.sort(key=lambda it: bool(it[1]["properties"].get("forced_track")))
    return candidates[0]


def extract_track(
    path: Path, ordinal: int, out: Path, fmt: str, first_minutes: float | None
) -> None:
    """Copy one subtitle track into its own file (fmt: ffmpeg muxer name)."""
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(path), "-map", f"0:s:{ordinal}"]
    if first_minutes:
        cmd += ["-t", str(int(first_minutes * 60))]
    cmd += ["-c:s", "copy", "-f", fmt, str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"ffmpeg extract failed: {r.stderr.strip()}")


# ---------------------------------------------------------------------------
# PGS parsing
# ---------------------------------------------------------------------------


def decode_rle(data: bytes, w: int, h: int) -> list[bytearray]:
    """Decode PGS run-length data into rows of palette indices."""
    rows: list[bytearray] = []
    row = bytearray()
    i, n = 0, len(data)
    while i < n and len(rows) < h:
        b = data[i]
        i += 1
        if b:
            row.append(b)
            continue
        if i >= n:
            break
        b = data[i]
        i += 1
        if b == 0:  # end of line
            row.extend(b"\x00" * (w - len(row)))
            rows.append(row[:w])
            row = bytearray()
            continue
        flag = b & 0xC0
        if flag == 0x00:
            run, color = b & 0x3F, 0
        elif flag == 0x40:
            run, color = ((b & 0x3F) << 8) | data[i], 0
            i += 1
        elif flag == 0x80:
            run, color = b & 0x3F, data[i]
            i += 1
        else:
            run, color = ((b & 0x3F) << 8) | data[i], data[i + 1]
            i += 2
        row.extend(bytes([color]) * run)
    while len(rows) < h:
        rows.append(bytearray(w))
    return rows


def parse_pgs(data: bytes) -> list[dict]:
    """
    Parse a .sup stream into display events:
      {"start": ms, "end": ms, "objects": [(x, y, w, h, rle, palette)]}
    """
    events: list[dict] = []
    palettes: dict[int, dict[int, tuple[int, int]]] = {}
    objects: dict[int, tuple[int, int, bytearray]] = {}
    partial: dict[int, list] = {}  # object id -> [w, h, bytearray]
    comp_objs: list[tuple[int, int, int]] = []  # (object id, x, y)
    comp_pal = 0
    comp_pts = 0
    open_event: dict | None = None
    pos, n = 0, len(data)

    while pos + 13 <= n:
        if data[pos : pos + 2] != PGS_MAGIC:
            pos += 1  # resync on garbage
            continue
        pts, _dts, seg_type, size = struct.unpack(">IIBH", data[pos + 2 : pos + 13])
        body = data[pos + 13 : pos + 13 + size]
        pos += 13 + size

        if seg_type == SEG_PCS:
            if open_event is not None:
                open_event["end"] = pts // 90
                events.append(open_event)
                open_event = None
            state = body[7]
            comp_pal = body[9]
            nobj = body[10]
            comp_pts = pts // 90
            comp_objs = []
            if state == 0x80:  # epoch start: all earlier definitions are void
                palettes.clear()
                objects.clear()
                partial.clear()
            off = 11
            for _ in range(nobj):
                oid, _win, crop, x, y = struct.unpack(">HBBHH", body[off : off + 8])
                comp_objs.append((oid, x, y))
                off += 8 + (8 if crop & 0x40 else 0)

        elif seg_type == SEG_PDS:
            pal = palettes.setdefault(body[0], {})
            for off in range(2, len(body) - 4, 5):
                idx, y, _cr, _cb, a = body[off : off + 5]
                pal[idx] = (y, a)

        elif seg_type == SEG_ODS:
            oid = struct.unpack(">H", body[0:2])[0]
            seq = body[3]
            if seq & 0x80:  # first fragment
                w, h = struct.unpack(">HH", body[7:11])
                partial[oid] = [w, h, bytearray(body[11:])]
            elif oid in partial:
                partial[oid][2].extend(body[4:])
            if seq & 0x40 and oid in partial:  # last fragment
                w, h, rle = partial.pop(oid)
                objects[oid] = (w, h, rle)

        elif seg_type == SEG_END:
            if comp_objs:
                pal = dict(palettes.get(comp_pal, {}))
                objs = []
                for oid, x, y in comp_objs:
                    if oid in objects:
                        w, h, rle = objects[oid]
                        objs.append((x, y, w, h, bytes(rle), pal))
                if objs:
                    open_event = {"start": comp_pts, "end": None, "objects": objs}

    if open_event is not None:
        open_event["end"] = open_event["start"] + TAIL_MS
        events.append(open_event)
    return events


# ---------------------------------------------------------------------------
# VobSub parsing
# ---------------------------------------------------------------------------


def parse_idx(text: str) -> tuple[list[tuple[int, int, int]], list[tuple[int, int]]]:
    """
    Parse a VobSub .idx into (palette, entries):
      palette = 16 x (r, g, b) reduced to (luma, 0); entries = [(start ms, filepos)]
    """
    m = re.search(r"^palette:(.*)$", text, re.MULTILINE)
    if not m:
        raise RuntimeError("VobSub index has no palette")
    luma = []
    for rgb in m.group(1).split(","):
        r, g, b = bytes.fromhex(rgb.strip())
        luma.append(round(0.299 * r + 0.587 * g + 0.114 * b))
    entries = []
    for h, mn, s, ms, pos in re.findall(
        r"^timestamp: (\d+):(\d+):(\d+):(\d+), filepos: ([0-9a-fA-F]+)",
        text,
        re.MULTILINE,
    ):
        start = ((int(h) * 60 + int(mn)) * 60 + int(s)) * 1000 + int(ms)
        entries.append((start, int(pos, 16)))
    return luma, entries


def read_spu(chunk: bytes) -> bytes:
    """Reassemble one subtitle packet from the MPEG program stream around it."""
    spu = bytearray()
    stream = None
    pos, n = 0, len(chunk)
    while pos + 6 <= n:
        if chunk[pos : pos + 3] != b"\x00\x00\x01":
            pos += 1
            continue
        code = chunk[pos + 3]
        if code == 0xBA:  # pack header, with optional stuffing
            if pos + 14 > n:
                break
            pos += 14 + (chunk[pos + 13] & 0x07)
            continue
        size = struct.unpack(">H", chunk[pos + 4 : pos + 6])[0]
        body = chunk[pos + 6 : pos + 6 + size]
        pos += 6 + size
        if code != 0xBD or len(body) < 4:  # only private stream 1 holds subtitles
            continue
        start = 3 + body[2]  # skip PES flags and header
        if start >= len(body):
            continue
        if stream is None:
            stream = body[start]
        if body[start] == stream:
            spu.extend(body[start + 1 :])
        if len(spu) >= 2 and len(spu) >= struct.unpack(">H", spu[:2])[0]:
            break
    return bytes(spu)


def decode_vobsub_rle(
    spu: bytes, w: int, h: int, offsets: tuple[int, int]
) -> list[bytearray]:
    """Decode interlaced DVD run-length data into rows of 2-bit pixel values."""
    rows = [bytearray(w) for _ in range(h)]
    limit = len(spu) * 2
    for field, offset in enumerate(offsets):
        nib = offset * 2

        def take() -> int:
            nonlocal nib
            if nib >= limit:
                return 0
            byte = spu[nib >> 1]
            value = byte & 0x0F if nib & 1 else byte >> 4
            nib += 1
            return value

        for y in range(field, h, 2):
            x = 0
            while x < w and nib < limit:
                code = take()
                for threshold in (0x4, 0x10, 0x40):
                    if code >= threshold:
                        break
                    code = (code << 4) | take()
                run = code >> 2 or w - x  # run 0 means "to the end of the line"
                run = min(run, w - x)
                rows[y][x : x + run] = bytes([code & 0x03]) * run
                x += run
            nib += nib & 1  # each line starts on a byte boundary
    return rows


def parse_spu(spu: bytes, luma: list[int]) -> dict | None:
    """
    Decode one subtitle packet:
      {"delay": ms, "duration": ms or None, "object": (x, y, w, h, data, palette)}
    """
    if len(spu) < 4:
        return None
    ctrl = struct.unpack(">H", spu[2:4])[0]
    start = stop = None
    colors = alphas = area = offsets = None
    seen: set[int] = set()

    while ctrl not in seen and ctrl + 4 <= len(spu):
        seen.add(ctrl)
        date, following = struct.unpack(">HH", spu[ctrl : ctrl + 4])
        ms = date * 1024 // 90
        i = ctrl + 4
        while i < len(spu):
            cmd = spu[i]
            i += 1
            if cmd in (0x00, 0x01):  # (forced) start display
                start = ms
            elif cmd == 0x02:  # stop display
                stop = ms
            elif cmd in (0x03, 0x04):  # palette / alpha, listed for pixel 3..0
                a, b = spu[i], spu[i + 1]
                values = [b & 0x0F, b >> 4, a & 0x0F, a >> 4]
                if cmd == 0x03:
                    colors = values
                else:
                    alphas = values
                i += 2
            elif cmd == 0x05:  # display area, four 12-bit numbers
                v = int.from_bytes(spu[i : i + 6], "big")
                area = [(v >> shift) & 0xFFF for shift in (36, 24, 12, 0)]
                i += 6
            elif cmd == 0x06:  # offsets of the two interlaced fields
                offsets = struct.unpack(">HH", spu[i : i + 4])
                i += 4
            elif cmd == 0x07:  # mid-subtitle colour changes; not needed for OCR
                i += struct.unpack(">H", spu[i : i + 2])[0]
            else:  # 0xFF end of sequence, or unknown
                break
        ctrl = following

    if None in (start, colors, alphas, area, offsets):
        return None
    x1, x2, y1, y2 = area
    w, h = x2 - x1 + 1, y2 - y1 + 1
    if w <= 0 or h <= 0:
        return None
    # The brightest visible colour is the text; stretch it to full strength so
    # dim palettes still render as dark ink. Outline and background become white.
    visible = [luma[colors[v]] * alphas[v] / 15 for v in range(4)]
    peak = max(visible) or 1
    palette = {v: (round(255 * visible[v] / peak), 255) for v in range(4)}
    return {
        "delay": start,
        "duration": None if stop is None else stop - start,
        "object": (x1, y1, w, h, (spu, offsets), palette),
    }


def parse_vobsub(idx_text: str, data: bytes) -> list[dict]:
    """Parse an .idx/.sub pair into display events shaped like parse_pgs output."""
    luma, entries = parse_idx(idx_text)
    events: list[dict] = []
    for i, (stamp, pos) in enumerate(entries):
        end_pos = entries[i + 1][1] if i + 1 < len(entries) else len(data)
        try:
            packet = parse_spu(read_spu(data[pos:end_pos]), luma)
        except (IndexError, struct.error):
            packet = None  # damaged packet: skip it, keep the rest
        if packet is None:
            continue
        start = stamp + packet["delay"]
        if packet["duration"] is not None:
            end = start + packet["duration"]
        elif i + 1 < len(entries):
            end = min(entries[i + 1][0], start + TAIL_MS)
        else:
            end = start + TAIL_MS
        events.append({"start": start, "end": end, "objects": [packet["object"]]})
    return events


# ---------------------------------------------------------------------------
# Rendering + OCR
# ---------------------------------------------------------------------------


def render_pgm(
    w: int, h: int, rows: list[bytearray], palette: dict, scale: int
) -> bytes:
    """Render one subtitle bitmap as dark-text-on-white binary PGM."""
    # Opaque light fill -> near black, dark outline -> near white, transparent -> white.
    lut = bytearray([255] * 256)
    for idx, (y, a) in palette.items():
        lut[idx] = max(0, min(255, round(255 - y * (a / 255))))
    out_w, out_h = w * scale + 2 * PAD, h * scale + 2 * PAD
    blank = b"\xff" * out_w
    lines = [blank] * PAD
    border = b"\xff" * PAD
    for row in rows:
        pixels = bytes(row).translate(bytes(lut))
        if scale > 1:
            wide = bytearray(w * scale)
            for k in range(scale):
                wide[k::scale] = pixels
            pixels = bytes(wide)
        lines.extend([border + pixels + border] * scale)
    lines.extend([blank] * PAD)
    return b"P5\n%d %d\n255\n" % (out_w, out_h) + b"".join(lines)


def ocr(pgm: bytes, lang: str) -> str:
    env = dict(os.environ, OMP_THREAD_LIMIT="1")  # we parallelise across images instead
    r = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", lang, "--psm", "6"],
        input=pgm,
        capture_output=True,
        env=env,
        check=False,
    )
    return r.stdout.decode("utf-8", "replace")


def clean(text: str) -> str:
    lines = []
    for ln in text.splitlines():
        ln = " ".join(ln.replace("|", "I").split())
        if ln:
            lines.append(ln)
    return "\n".join(lines)


def ocr_event(ev: dict, lang: str) -> str:
    # One bitmap per text line is common; order them top to bottom.
    parts = []
    for x, y, w, h, data, pal in sorted(ev["objects"], key=lambda o: (o[1], o[0])):
        if not (w and h):
            continue
        if isinstance(data, bytes):  # PGS run-length data
            pgm = render_pgm(w, h, decode_rle(data, w, h), pal, 1)
        else:  # VobSub: (packet, field offsets)
            pgm = render_pgm(
                w, h, decode_vobsub_rle(data[0], w, h, data[1]), pal, VOBSUB_SCALE
            )
        parts.append(clean(ocr(pgm, lang)))
    return "\n".join(p for p in parts if p)


def ocr_events(events: list[dict], lang: str, jobs: int) -> list[dict]:
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        texts = list(pool.map(lambda e: ocr_event(e, lang), events))
    cues: list[dict] = []
    for ev, text in zip(events, texts):
        if not text:
            continue
        # Fades and palette-only updates repeat a cue; merge identical neighbours.
        if cues and cues[-1]["text"] == text and ev["start"] - cues[-1]["end"] < 200:
            cues[-1]["end"] = ev["end"]
        else:
            cues.append({"start": ev["start"], "end": ev["end"], "text": text})
    return cues


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def write_txt(cues: list[dict], out: Path) -> None:
    with out.open("w", encoding="utf-8") as f:
        for c in cues:
            f.write(f"[{fmt_ts(c['start'])}] {c['text'].replace(chr(10), ' / ')}\n")


def write_srt(cues: list[dict], out: Path) -> None:
    with out.open("w", encoding="utf-8") as f:
        for i, c in enumerate(cues, 1):
            f.write(
                f"{i}\n{fmt_ts(c['start'], ',')} --> {fmt_ts(c['end'], ',')}\n"
                f"{c['text']}\n\n"
            )


# ---------------------------------------------------------------------------
# Track readers
# ---------------------------------------------------------------------------


def read_pgs_track(
    path: Path, ordinal: int, tmp: Path, first_minutes: float | None
) -> list[dict]:
    sup = tmp / "track.sup"
    extract_track(path, ordinal, sup, "sup", first_minutes)
    return parse_pgs(sup.read_bytes())


def read_vobsub_track(
    path: Path, ordinal: int, tmp: Path, first_minutes: float | None
) -> list[dict]:
    # ffmpeg cannot write .idx/.sub, so cut the track into an .mks for mkvextract.
    mks = tmp / "track.mks"
    extract_track(path, ordinal, mks, "matroska", first_minutes)
    r = subprocess.run(
        ["mkvextract", str(mks), "tracks", f"0:{tmp / 'track.sub'}"],
        capture_output=True,
        text=True,
        check=False,
    )
    idx, data = tmp / "track.idx", tmp / "track.sub"
    if r.returncode not in (0, 1) or not idx.exists() or not data.exists():
        raise RuntimeError(f"mkvextract failed: {r.stderr.strip() or r.stdout.strip()}")
    return parse_vobsub(
        idx.read_text(encoding="utf-8", errors="replace"), data.read_bytes()
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def process(path: Path, rel: Path, args: argparse.Namespace) -> dict:
    out_base = args.out_dir / rel
    out = out_base.with_name(out_base.name + f".{args.format}")
    if out.exists() and not args.force:
        return {
            "path": str(path),
            "output": str(out),
            "skipped": "exists (use --force)",
        }

    ordinal, track = pick_track(path, args.lang, args.track_id)
    codec = track["codec"]
    if "PGS" in codec:
        read_events = read_pgs_track
    elif codec == "VobSub":
        read_events = read_vobsub_track
    else:
        raise RuntimeError(
            f"unsupported subtitle codec '{codec}' (only HDMV PGS and VobSub)"
        )

    with tempfile.TemporaryDirectory(prefix="mkv-extract-subtitles-") as tmp:
        events = read_events(path, ordinal, Path(tmp), args.first_minutes)

    cues = ocr_events(events, args.ocr_lang, args.jobs)
    out.parent.mkdir(parents=True, exist_ok=True)
    (write_srt if args.format == "srt" else write_txt)(cues, out)
    return {
        "path": str(path),
        "output": str(out),
        "track_id": track["id"],
        "language": track["properties"].get("language"),
        "bitmaps": len(events),
        "cues": len(cues),
        "last_cue_ms": cues[-1]["start"] if cues else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Extract PGS or VobSub subtitles from MKVs and OCR them to text.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument(
        "paths", nargs="+", type=Path, help=".mkv files or folders (recursive)"
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=Path("mkv-extract-subtitles"),
        help="where transcripts go",
    )
    ap.add_argument(
        "--format",
        choices=("txt", "srt"),
        default="txt",
        help="txt = '[H:MM:SS.mmm] line'",
    )
    ap.add_argument(
        "--first-minutes",
        type=float,
        default=None,
        help="only the first N minutes (fast; enough to identify an episode)",
    )
    ap.add_argument(
        "--lang",
        default="eng",
        help="subtitle track language to select (mkv language code)",
    )
    ap.add_argument(
        "--track-id", type=int, default=None, help="mkvmerge track id; overrides --lang"
    )
    ap.add_argument("--ocr-lang", default="eng", help="tesseract language data to use")
    ap.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 2,
        help="parallel tesseract processes",
    )
    ap.add_argument(
        "--force", action="store_true", help="overwrite existing transcripts"
    )
    ap.add_argument(
        "--agent",
        "--json",
        action="store_true",
        help="JSON Lines summary on stdout, no progress (or MKV_TOOLS_AGENT=1)",
    )
    args = ap.parse_args()

    require_tools()
    agent = is_agent_mode(args)
    files = find_mkvs(args.paths)
    if not files:
        print("No .mkv files found.", file=sys.stderr)
        return 1

    failed = False
    for i, (path, rel) in enumerate(files, 1):
        if not agent and sys.stderr.isatty():
            print(f"[{i}/{len(files)}] {path.name}", file=sys.stderr)
        try:
            result = process(path, rel, args)
        except Exception as e:  # keep going; report per file
            failed = True
            result = {"path": str(path), "error": str(e)}
        if agent:
            print(json.dumps(result))
        elif "error" in result:
            print(f"ERROR {path}: {result['error']}", file=sys.stderr)
        elif "skipped" in result:
            print(f"skip  {path.name}: {result['skipped']}")
        else:
            print(f"{path.name}: {result['cues']} cues -> {result['output']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
