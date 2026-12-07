#!/usr/bin/env python3
"""
codec-renamer: rename video files to reflect their ACTUAL codecs.

Uses ffprobe to read the real video and audio codecs from the container,
then rewrites codec tags in the filename (e.g. x264 -> H265, AC3 -> EAC3).

Requires: ffmpeg/ffprobe on PATH. Python 3.8+.
Usage:
  python codec-renamer.py /path/to/movies            # dry run (default)
  python codec-renamer.py /path/to/movies --apply    # really rename
  python codec-renamer.py . --recursive --apply
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".webm", ".mpg", ".wmv"}

# ffprobe codec_name -> pretty tag used in release-style filenames
VIDEO_TAGS = {
    "h264": "H264",
    "hevc": "H265",
    "h265": "H265",
    "av1": "AV1",
    "vp9": "VP9",
    "vp8": "VP8",
    "mpeg2video": "MPEG2",
    "mpeg4": "MPEG4",
    "vc1": "VC1",
    "mpegvideo": "MPEG2",
}

AUDIO_TAGS = {
    "aac": "AAC",
    "ac3": "AC3",
    "eac3": "EAC3",
    "dts": "DTS",
    "truehd": "TrueHD",
    "flac": "FLAC",
    "mp3": "MP3",
    "opus": "OPUS",
    "vorbis": "VORBIS",
    "pcm_s16le": "PCM",
    "pcm_s24le": "PCM",
    "alac": "ALAC",
    "wmav2": "WMA",
}

# Old codec tags that may appear in a release name, mapped to what we search for.
OLD_VIDEO_PATTERNS = [
    re.compile(r"\b[xh][-.\s]?26[45]\b", re.IGNORECASE),
    re.compile(r"\b[xh]264\b", re.IGNORECASE),
    re.compile(r"\bhevc\b", re.IGNORECASE),
    re.compile(r"\bavc\b", re.IGNORECASE),
    re.compile(r"\bav1\b", re.IGNORECASE),
    re.compile(r"\bvp9\b", re.IGNORECASE),
    re.compile(r"\bXviD\b", re.IGNORECASE),
    re.compile(r"\bDivX\b", re.IGNORECASE),
]

OLD_AUDIO_PATTERNS = [
    re.compile(r"\b(e[-.\s]?ac[-.\s]?3|ddp|dd\+|ddpa)\b", re.IGNORECASE),
    re.compile(r"\b(ac[-.\s]?3|dd5\.?1|dd2\.?0)\b", re.IGNORECASE),
    re.compile(r"\bdts(-?hd)?(-?ma)?\b", re.IGNORECASE),
    re.compile(r"\btruehd\b", re.IGNORECASE),
    re.compile(r"\baac(2\.0|5\.1)?\b", re.IGNORECASE),
    re.compile(r"\bflac\b", re.IGNORECASE),
    re.compile(r"\b(mp3|opus|vorbis)\b", re.IGNORECASE),
]

SOURCE_TAGS = ["BluRay", "BDRip", "BRRip", "WEB-DL", "WEBRip", "HDTV", "DVD"]


def probe(path: Path):
    """Return (video_tag, audio_tag, extra_audio_tags) or None on failure."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        sys.exit("Error: ffprobe not found. Install ffmpeg first (https://ffmpeg.org).")
    cmd = [
        ffprobe, "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name",
        "-of", "json", str(path),
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=True)
        streams = json.loads(out.stdout).get("streams", [])
        vtag = VIDEO_TAGS.get(streams[0]["codec_name"].lower()) if streams else None

        cmd_a = [
            ffprobe, "-v", "error",
            "-select_streams", "a",
            "-show_entries", "stream=codec_name",
            "-of", "json", str(path),
        ]
        out = subprocess.run(cmd_a, capture_output=True, text=True, check=True)
        astreams = json.loads(out.stdout).get("streams", [])
        acodecs = [s.get("codec_name", "").lower() for s in astreams if s.get("codec_name")]
        atag = AUDIO_TAGS.get(acodecs[0]) if acodecs else None
        extra = [AUDIO_TAGS.get(c, c.upper()) for c in acodecs[1:]]
        return vtag, atag, extra
    except (subprocess.CalledProcessError, json.JSONDecodeError, KeyError, IndexError):
        return None


def new_name(path: Path, vtag, atag):
    """Rewrite codec tags in the filename based on probed codecs."""
    stem = path.stem
    ext = path.suffix  # keep original extension (e.g. .mkv)

    # 1) Video tag
    replaced_video = False
    if vtag:
        for pat in OLD_VIDEO_PATTERNS:
            new_stem, n = pat.subn(vtag, stem)
            if n:
                stem = new_stem
                replaced_video = True
                break
        if not replaced_video and not any(p.search(stem) for p in OLD_VIDEO_PATTERNS):
            # no video tag present: insert before resolution/source tag if possible
            m = re.search(r"\b(2160p|1080p|720p|480p)\b", stem, re.IGNORECASE)
            if m:
                stem = stem[: m.start()] + vtag + "." + stem[m.start():]
                replaced_video = True

    # 2) Audio tag (first audio stream only; extras are ignored for the name)
    if atag:
        for pat in OLD_AUDIO_PATTERNS:
            new_stem, n = pat.subn(atag, stem)
            if n:
                stem = new_stem
                break

    # 3) Normalize separators: "H265-XYZ" -> "H265.XYZ", collapse dots
    stem = re.sub(r"(?<=H265)-", ".", stem)
    stem = re.sub(r"(?<=H264)-", ".", stem)
    stem = re.sub(r"\.{2,}", ".", stem).strip(". -_")

    return path.with_name(stem + ext), replaced_video


def main():
    ap = argparse.ArgumentParser(
        description="Rename video files so the codec tags match the actual (ffprobe) codecs."
    )
    ap.add_argument("path", type=Path, help="File or directory with video files")
    ap.add_argument("--apply", action="store_true",
                    help="Actually rename (default: dry run)")
    ap.add_argument("-r", "--recursive", action="store_true",
                    help="Recurse into subdirectories")
    args = ap.parse_args()

    root = args.path
    files = (
        sorted(p for p in root.rglob("*") if p.suffix.lower() in VIDEO_EXTS)
        if args.recursive else
        sorted(p for p in root.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS)
    ) if root.is_dir() else [root]

    if not files:
        print("No video files found.")
        return

    changed = skipped = errors = 0
    for f in files:
        result = probe(f)
        if result is None:
            print(f"[ERROR]   probe failed: {f.name}")
            errors += 1
            continue
        vtag, atag, _ = result
        if not vtag:
            print(f"[SKIP]    no video codec detected: {f.name}")
            skipped += 1
            continue
        target, _ = new_name(f, vtag, atag)
        if target == f:
            print(f"[OK]      {f.name}")
            continue
        action = "RENAME " if args.apply else "WOULD  "
        print(f"[{action}] {f.name}")
        print(f"[    ->] {target.name}")
        if args.apply:
            if target.exists():
                print(f"[ERROR]   target already exists, skipping: {target.name}")
                errors += 1
                continue
            f.rename(target)
        changed += 1

    mode = "RENAMED" if args.apply else "WOULD RENAME"
    print(f"\n{mode}: {changed}, skipped: {skipped}, errors: {errors}")
    if not args.apply:
        print("This was a dry run. Add --apply to rename for real.")


if __name__ == "__main__":
    main()