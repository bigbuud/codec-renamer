#!/usr/bin/env python3
"""
Codec Renamer Dashboard
Web UI (Flask) that scans video files, probes their ACTUAL codecs with
ffprobe, shows the proposed rename, and renames on one click.

Designed to run in Docker on a NAS. See README.md / docker-compose.yml.
Requires: ffmpeg/ffprobe on PATH. Python 3.10+.
"""

import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request

MEDIA_DIR = Path("/media")
VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".webm"}
# Bestanden naast de film die mee hernoemd worden (zelfde naam + eventuele taal/forced-deel)
SIDECAR_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup", ".smi", ".nfo"}

VIDEO_TAGS = {
    "h264": "H264", "hevc": "H265", "h265": "H265", "av1": "AV1",
    "vp9": "VP9", "vp8": "VP8", "mpeg2video": "MPEG2", "mpeg4": "MPEG4",
    "vc1": "VC1", "mpegvideo": "MPEG2",
}
AUDIO_TAGS = {
    "aac": "AAC", "ac3": "AC3", "eac3": "EAC3", "dts": "DTS",
    "truehd": "TrueHD", "flac": "FLAC", "mp3": "MP3", "opus": "OPUS",
    "vorbis": "VORBIS", "pcm_s16le": "PCM", "pcm_s24le": "PCM",
    "alac": "ALAC", "wmav2": "WMA",
}
OLD_VIDEO_PATTERNS = [
    re.compile(r"\b[xh][-.\s]?26[45]\b", re.IGNORECASE),
    re.compile(r"\bhevc\b", re.IGNORECASE),
    re.compile(r"\bavc\b", re.IGNORECASE),
    re.compile(r"\bXviD\b"), re.compile(r"\bDivX\b"),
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

app = Flask(__name__)
_lock = threading.Lock()

PAGE = """<!doctype html>
<html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Codec Renamer Dashboard</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--fg:#e6e8ee;--mut:#8b93a7;--ok:#39c07d;--warn:#e6b455;--err:#e05d5d;--acc:#5b8cff}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;gap:16px;padding:14px 22px;background:var(--card);border-bottom:1px solid #232838;position:sticky;top:0}
header h1{font-size:18px;margin:0;flex:1}
button{background:var(--acc);border:0;color:#fff;padding:9px 16px;border-radius:8px;font-size:14px;cursor:pointer}
button.ghost{background:#242a3a}button:disabled{opacity:.5;cursor:default}
main{padding:22px;max-width:1400px;margin:auto}
.bar{display:flex;gap:10px;align-items:center;margin-bottom:14px;flex-wrap:wrap}
.bar .count{color:var(--mut);font-size:13px}
table{width:100%;border-collapse:collapse;background:var(--card);border-radius:10px;overflow:hidden}
th,td{padding:10px 12px;text-align:left;border-bottom:1px solid #232838;font-size:14px;vertical-align:top}
th{background:#1c2130;color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.05em}
td .arrow{color:var(--mut)}
.new{color:var(--ok);word-break:break-all}.side{color:var(--mut);font-size:12px;margin-top:3px;word-break:break-all}.new .side{color:#7bbf9c}code{background:#0a0c10;padding:2px 6px;border-radius:4px;font-size:13px}
.tag{display:inline-block;padding:2px 8px;border-radius:20px;font-size:12px;margin:1px}
.tag.v{background:#1d2c4d;color:#8db0ff}.tag.a{background:#2c2417;color:#e6c17a}
.status{padding:10px 14px;border-radius:8px;margin-bottom:12px;display:none}
.status.ok{display:block;background:#12291f;color:var(--ok)}
.status.err{display:block;background:#2c1518;color:var(--err)}
.spin{display:inline-block;width:14px;height:14px;border:2px solid var(--mut);border-top-color:var(--acc);border-radius:50%;animation:sp 1s linear infinite;vertical-align:-2px;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
.footer{color:var(--mut);font-size:13px;margin-top:16px}
</style></head><body>
<header><h1>🎬 Codec Renamer Dashboard</h1>
<span id="scanning"></span>
<button class="ghost" onclick="scan()">Opnieuw scannen</button>
<button onclick="applyAll()" id="applyBtn">Alles hernoemen</button></header>
<main>
<div id="status" class="status"></div>
<div class="bar">
  <label><input type="checkbox" id="selAll" onchange="toggleAll(this.checked)"> selecteer alles</label>
  <span class="count" id="count"></span>
</div>
<table><thead><tr><th></th><th>Huidige bestandsnaam</th><th>Gedetecteerd</th><th>Nieuwe naam</th><th>Status</th></tr></thead>
<tbody id="rows"><tr><td colspan="5">Nog niet gescand. Klik "Opnieuw scannen".</td></tr></tbody></table>
<p class="footer">Dry-run weergave: niets wordt hernoemd tot je op "Alles hernoemen" klikt.
Geselecteerde rijen worden meegepakt; zonder selectie worden alle wijzigbare bestanden hernoemd.</p>
</main>
<script>
let items=[];
function esc(t){return String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function show(el,msg,cls){const s=document.getElementById('status');s.className='status '+cls;s.textContent=msg;}
async function scan(){
  document.getElementById('scanning').innerHTML='<span class="spin"></span>scannen...';
  const r=await fetch('/api/scan');const j=await r.json();
  items=j.items;render();
  document.getElementById('scanning').textContent='';
  if(j.error)show('err',j.error,'err');
}
function render(){
  const tb=document.getElementById('rows');tb.innerHTML='';
  let changed=0;
  items.forEach((it,i)=>{
    const tr=document.createElement('tr');
    const canRename=it.new_name&&it.new_name!==it.name&&!it.conflict;
    if(canRename)changed++;
    const codec=(it.vtag?'<span class="tag v">'+esc(it.vtag)+'</span>':'')+(it.atag?' <span class="tag a">'+esc(it.atag)+'</span>':'')+(it.extra||[]).map(e=>' <span class="tag a">'+esc(e)+'</span>').join('');
    tr.innerHTML='<td>'+(canRename?'<input type="checkbox" class="pick" data-i="'+i+'">':'')+'</td>'+
      '<td><code>'+esc(it.name)+'</code>'+(it.sidecars||[]).map(n=>'<div class="side">+ '+esc(n)+'</div>').join('')+'</td>'+
      '<td>'+codec+'</td>'+
      '<td class="new">'+(it.new_name?esc(it.new_name)+(it.new_sidecars||[]).map(n=>'<div class="side">+ '+esc(n)+'</div>').join(''):'<span class="arrow">-</span>')+'</td>'+
      '<td>'+(it.error?'<span style="color:var(--err)">'+esc(it.error)+'</span>':canRename?'gereed':'ok')+'</td>';
    tb.appendChild(tr);
  });
  document.getElementById('count').textContent=items.length+' bestanden, '+changed+' te hernoemen';
  document.getElementById('applyBtn').disabled=changed===0;
}
function toggleAll(on){document.querySelectorAll('.pick').forEach(c=>c.checked=on);}
async function applyAll(){
  const idx=[...document.querySelectorAll('.pick')].filter(c=>c.checked).map(c=>+c.dataset.i);
  const body={paths:idx.length?idx.map(i=>items[i].path):null};
  document.getElementById('applyBtn').disabled=true;
  const r=await fetch('/api/apply',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json();
  if(j.error)show('err',j.error,'err');else show(j.errors?'err':'ok',j.renamed+' films hernoemd'+(j.sidecars?' (+'+j.sidecars+' bijbehorende bestanden)':'')+(j.errors?', '+j.errors+' fouten':''),j.errors?'err':'ok');
  scan();
}
scan();
</script></body></html>"""


def ffprobe_streams(path: Path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None, "ffprobe niet gevonden in de container"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "stream=codec_name,codec_type:stream_disposition=attached_pic",
             "-of", "json", str(path)],
            capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout).get("streams", []), None
    except Exception as e:
        return None, str(e)


def build_new_name(stem: str, vtag: str | None, atag: str | None) -> str:
    if vtag:
        replaced = False
        for pat in OLD_VIDEO_PATTERNS:
            stem, n = pat.subn(vtag, stem)
            if n:
                replaced = True
                break
        if not replaced and not any(p.search(stem) for p in OLD_VIDEO_PATTERNS):
            m = re.search(r"\b(2160p|1080p|720p|480p)\b", stem, re.IGNORECASE)
            if m:
                stem = stem[:m.start()] + vtag + "." + stem[m.start():]
    if atag:
        for pat in OLD_AUDIO_PATTERNS:
            stem, n = pat.subn(atag, stem)
            if n:
                break
    stem = re.sub(r"(?<=H265)-", ".", stem)
    stem = re.sub(r"(?<=H264)-", ".", stem)
    stem = re.sub(r"\.{2,}", ".", stem).strip(". -_")
    return stem


def sidecars_of(path: Path):
    """Bijbehorende bestanden (ondertitels, nfo) van een video in dezelfde map.

    'Film.mkv' -> 'Film.srt', 'Film.nl.srt', 'Film.en.forced.srt', 'Film.nfo'.
    Heeft de map ook 'Film.Extended.mkv', dan hoort 'Film.Extended.nl.srt' bij die film
    (langste passende bestandsnaam wint).
    """
    try:
        entries = sorted(path.parent.iterdir())
    except OSError:
        return []
    stems = [e.stem for e in entries
             if e.is_file() and e.suffix.lower() in VIDEO_EXTS]
    found = []
    for e in entries:
        if not e.is_file() or e.suffix.lower() not in SIDECAR_EXTS:
            continue
        owners = [st for st in stems if e.name.startswith(st + ".")]
        if owners and max(owners, key=len) == path.stem:
            found.append(e)
    return found


def scan_item(path: Path) -> dict:
    streams, err = ffprobe_streams(path)
    item = {"path": str(path), "name": path.name, "new_name": None,
            "vtag": None, "atag": None, "extra": [], "error": err,
            "sidecars": [], "new_sidecars": [], "conflict": False}
    if not streams:
        return item
    videos = [s for s in streams if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic")]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if videos:
        item["vtag"] = VIDEO_TAGS.get((videos[0].get("codec_name") or "").lower())
    acodecs = [s["codec_name"].lower() for s in audios if s.get("codec_name")]
    if acodecs:
        item["atag"] = AUDIO_TAGS.get(acodecs[0], acodecs[0].upper())
        item["extra"] = [AUDIO_TAGS.get(c, c.upper()) for c in acodecs[1:]]
    if not item["vtag"]:
        item["error"] = item["error"] or "geen videocodec gedetecteerd"
        return item
    new_stem = build_new_name(path.stem, item["vtag"], item["atag"])
    target = path.with_name(new_stem + path.suffix)
    item["new_name"] = target.name if target != path else None
    if item["new_name"]:
        sides = sidecars_of(path)
        item["sidecars"] = [x.name for x in sides]
        item["new_sidecars"] = [new_stem + x.name[len(path.stem):] for x in sides]
        if target.exists() or any((path.parent / n).exists() for n in item["new_sidecars"]):
            item["conflict"] = True
            item["error"] = item["error"] or "doelnaam bestaat al"
    return item


def iter_videos():
    for p in sorted(MEDIA_DIR.rglob("*")):
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
            yield p


def safe_path(raw):
    """Resolve a client-supplied path; only allow video files inside MEDIA_DIR."""
    try:
        p = Path(raw).resolve()
        p.relative_to(MEDIA_DIR.resolve())
    except (ValueError, OSError, TypeError):
        return None
    if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
        return p
    return None


@app.route("/")
def index():
    return render_template_string(PAGE)


@app.route("/api/scan")
def api_scan():
    with _lock:
        if not MEDIA_DIR.is_dir():
            return jsonify({"items": [], "error": "/media bestaat niet in de container"})
        return jsonify({"items": [scan_item(p) for p in iter_videos()]})


@app.route("/api/apply", methods=["POST"])
def api_apply():
    """Rename the given files (by path). paths=null -> everything that needs renaming."""
    with _lock:
        body = request.get_json(silent=True) or {}
        paths = body.get("paths")
        if paths is None:
            targets = list(iter_videos()) if MEDIA_DIR.is_dir() else []
        else:
            targets = [p for p in (safe_path(x) for x in paths) if p]
        renamed = side_renamed = errors = 0
        for p in targets:
            item = scan_item(p)
            if not item["new_name"]:
                continue
            if item["conflict"]:
                errors += 1
                continue
            pairs = [(p, p.with_name(item["new_name"]))]
            pairs += [(p.parent / old, p.parent / new)
                      for old, new in zip(item["sidecars"], item["new_sidecars"])]
            done = []
            try:
                for src, dst in pairs:
                    src.rename(dst)
                    done.append((src, dst))
            except OSError:
                # alles of niets: draai al gedane hernoemingen terug
                for src, dst in reversed(done):
                    try:
                        dst.rename(src)
                    except OSError:
                        pass
                errors += 1
                continue
            renamed += 1
            side_renamed += len(pairs) - 1
        return jsonify({"renamed": renamed, "sidecars": side_renamed, "errors": errors})


if __name__ == "__main__":
    # Dev only; the container runs waitress (see Dockerfile).
    app.run(host="0.0.0.0", port=8000)
