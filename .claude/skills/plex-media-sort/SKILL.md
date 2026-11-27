---
name: plex-media-sort
description: Identify MakeMKV DVD / Blu-ray rips (TV episodes, specials, movie extras) and produce reviewed mv commands that put them into Plex naming and folder layout. Use when asked to sort, rename, map, verify or check missing episodes in a media library such as /mnt/v/tv_shows or /mnt/v/movies.
---

# Plex media sorting

Work out what each ripped file is, then hand the user `mv` commands to run.

## Ground rules

- **Never move, rename, delete or modify anything in the library.** Reading is
  fine. Deliver commands; the user runs them.
- Write transcripts, frames and command files to a scratch directory (the
  session scratchpad, or one the user names), never next to the videos.
- State what was verified and how, and what rests on assumption. A wrong name
  delivered with confidence is the worst outcome.

## Tools

Run these from `"$(dotfiles-root)/scripts/video/"` with `python3`; each has
`--help`.

| Tool | Use |
| --- | --- |
| `mkv-scan.py --agent -r DIR` | Duration, size, chapters, resolution, codec, tracks as JSON Lines. Without `-r` it only reads DIR itself |
| `mkv-info.py` | Detail on a single file |
| `mkv-extract-subtitles.py PATH --agent --out-dir SCRATCH` | OCR Blu-ray (PGS) or DVD (VobSub) subtitles. `--first-minutes 5` is quick; `--track-id` picks another track |

`mkvmerge`, `mkvextract`, `ffmpeg` and `tesseract` are also on PATH.

## Workflow

1. **Inventory** every folder, recursively. Note disc labels, duplicate rips
   (same duration and size), files that are far longer than the rest (play-all)
   and gaps in title numbers (a title that failed to rip).
2. **Get the episode list** (number and title) from two web sources where
   possible. Disc order and broadcast order can differ, as can numbering between
   databases; say which one the names follow.
3. **Identify** each file with the strongest evidence available (below).
4. **Check for gaps**: every expected episode is assigned exactly once.
5. **Write the commands**, validate them, and deliver.

## Identification, strongest first

1. **On-screen title cards.** A second "signs" subtitle track often carries the
   episode title. List the tracks and OCR it with `--track-id`.
2. **Dialogue.** OCR the opening minutes and match against episode synopses.
3. **Chapter pattern against the play-all.** An episode's chapter offsets and
   duration (`mkvextract chapters FILE`) line up with exactly one position in the
   play-all of the same disc. This gives disc order reliably, and also works
   with a DVD play-all of the same episodes. Confirm the error is near zero and
   clearly better than the next best offset.
4. **Play-all window check.** Compare transcripts at the expected offsets.
5. **Disc and title order.** A starting hypothesis only; discs do get ripped
   out of order and titles can be shuffled.
6. **Runtime.** A hint for spotting specials and double episodes. Published
   runtimes are often wrong; do not reorder episodes on runtime alone.

Confirm a suspected swap or rotation on **every** file involved. One matching
frame or line does not prove the order of the others.

For extras without dialogue, sample frames with `ffmpeg` into a contact sheet
and look at it. Check audio languages and durations too.

## Plex naming

- Episodes: `Season 01/Show (Year) - s01e01 - Title.1080p.h264.mkv`. Take the
  resolution and codec tag from the scan (`.4k.hevc`, `.480p.mpeg2video`,
  `.576p.mpeg2video`). Follow the pattern already used in that show if it differs.
- Multi-episode and play-all files: `... - s01e01-e08.1080p.h264.mkv`.
- Specials: `Season 00/`, numbered to match the database Plex is using.
- Movies: `Movie (Year)/Movie (Year).mkv`.
- Extras, inside the show or movie folder, with free-form file names:
  `Behind The Scenes`, `Deleted Scenes`, `Featurettes`, `Interviews`, `Scenes`,
  `Shorts`, `Trailers`, `Other`.

## Writing the commands

- Library paths are NTFS: remove `\ / : * ? " < > |` from names (for example
  `1:23:45` becomes `1-23-45`).
- Single-quote every path; write an apostrophe as `'\''`. Use `mv -n`.
- Start with `cd '<show folder>' &&` and `mkdir -p` the target folders.
- Mark each gap in place, in this form:
  `# MISSING EPISODE HERE Show (Year) - s01e19 - Title.1080p.h264.mkv`
- Swaps and rotations need two phases: rename to `*.part`, then strip the suffix.
- Play-alls and duplicate DVD copies: **ask** whether to keep them, unless the
  user already said. To archive, move them to a path the user sets
  (`: "${ARCHIVE:?set ARCHIVE first}"`). To clear emptied folders use `rmdir`.
- Delete only when the user says the files are not needed. Put deletion in a
  **separate** block, name the folders explicitly, and guard it so it runs only
  when the expected episode and extra counts are present.

## Validate before delivering

Check with a script that every source exists, no target already exists, no
source or target repeats, and `bash -n` passes. List any files left unmoved and
why. Report anything that was not checked.
