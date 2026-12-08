#!/usr/bin/env python3
"""
Codec Renamer Dashboard
Web UI (Flask) that scans video files, probes their ACTUAL codecs with
ffprobe, shows the proposed rename, and renames on one click.

Designed to run in Docker on a NAS. See README.md / docker-compose.yml.
Requires: ffmpeg/ffprobe on PATH. Python 3.10+.
"""

import json
import os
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
# Synology-/systeemmappen: nooit scannen (o.a. @eaDir bevat SYNOPHOTO_FILM_M.mp4-voorbeelden)
SKIP_DIRS = {"@eaDir", "#recycle", "#snapshot", "@Recycle", "@tmp"}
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
header{display:flex;align-items:center;gap:16px;padding:14px 22px;background:var(--card);border-bottom:1px solid #232838;position:sticky;top:0;z-index:2}
header h1{font-size:18px;margin:0;flex:1}
button{background:var(--acc);border:0;color:#fff;padding:9px 16px;border-radius:8px;font-size:14px;cursor:pointer}
button.ghost{background:#242a3a}button:disabled{opacity:.5;cursor:default}
main{padding:22px;max-width:1400px;margin:auto}
.browser{background:var(--card);border-radius:10px;padding:14px 16px;margin-bottom:16px}
.crumbs{margin-bottom:10px;font-size:14px;color:var(--mut)}
.crumbs a{color:#8db0ff;cursor:pointer}
.dirs{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
.dirs a{background:#1c2130;padding:5px 11px;border-radius:8px;font-size:13px;cursor:pointer}
.dirs a:hover{background:#242a3a}
.scanbar{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.bar{display:flex;gap:10px;align-items:center;margin-bottom:14px;flex-wrap:wrap}
.count{color:var(--mut);font-size:13px}
table{width:100%;border-collapse:collapse;background:var(--card);border-radius:10px;overflow:hidden}
th,td{padding:10px 12px;text-align:left;border-bottom:1px solid #232838;font-size:14px;vertical-align:top}
th{background:#1c2130;color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.05em}
td .arrow{color:var(--mut)}
.new{color:var(--ok);word-break:break-all}code{background:#0a0c10;padding:2px 6px;border-radius:4px;font-size:13px;word-break:break-all}
.side{color:var(--mut);font-size:12px;margin-top:3px;word-break:break-all}.new .side{color:#7bbf9c}
.where{color:var(--mut);font-size:12px;margin-bottom:3px}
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
<button onclick="applyAll()" id="applyBtn" disabled>Alles hernoemen</button></header>
<main>
<div id="status" class="status"></div>
<div class="browser" id="browser">
  <div class="crumbs" id="crumbs"></div>
  <div class="dirs" id="dirs"></div>
  <div class="scanbar">
    <button onclick="scan()">Scan deze map</button>
    <label><input type="checkbox" id="rec" checked> inclusief submappen</label>
    <span class="count" id="folderinfo"></span>
  </div>
</div>
<div class="bar">
  <label><input type="checkbox" id="selAll" onchange="toggleAll(this.checked)"> selecteer alles</label>
  <span class="count" id="count"></span>
</div>
<table><thead><tr><th></th><th>Huidige bestandsnaam</th><th>Gedetecteerd</th><th>Nieuwe naam</th><th>Status</th></tr></thead>
<tbody id="rows"></tbody></table>
<p class="footer">Dry-run weergave: niets wordt hernoemd tot je op "Alles hernoemen" klikt.
Geselecteerde rijen worden meegepakt; zonder selectie worden alle wijzigbare bestanden in de lijst hernoemd.</p>
</main>
<script>
let items=[],scanned=false,cur='';
function esc(t){return String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function show(msg,cls){const s=document.getElementById('status');s.className='status '+cls;s.textContent=msg;}
function canRen(it){return it.new_name&&it.new_name!==it.name&&!it.conflict;}
function setItems(list,flag){items=list;scanned=flag;render();}
async function loadDirs(rel){
  let j;
  try{const r=await fetch('/api/dirs?path='+encodeURIComponent(rel));j=await r.json();}
  catch(e){show('Server niet bereikbaar','err');return;}
  if(j.error){if(rel){return loadDirs('');}show(j.error,'err');return;}
  cur=j.path;
  try{localStorage.setItem('dir',cur);}catch(e){}
  document.getElementById('status').className='status';
  const parts=cur?cur.split('/'):[];
  let c='<a data-go="">/media</a>';
  parts.forEach((p,i)=>{c+=' › <a data-go="'+esc(parts.slice(0,i+1).join('/'))+'">'+esc(p)+'</a>';});
  document.getElementById('crumbs').innerHTML=c;
  document.getElementById('dirs').innerHTML=j.dirs.length
    ?j.dirs.map(d=>'<a data-go="'+esc(d.rel)+'">📁 '+esc(d.name)+'</a>').join('')
    :'<span class="count">geen submappen</span>';
  document.getElementById('folderinfo').textContent=j.videos+(j.videos===1?' videobestand':' videobestanden')+' direct in deze map';
  setItems([],false);
}
async function scan(){
  const rec=document.getElementById('rec').checked;
  try{localStorage.setItem('rec',rec?'1':'0');}catch(e){}
  document.getElementById('scanning').innerHTML='<span class="spin"></span>scannen...';
  let j;
  try{const r=await fetch('/api/scan?path='+encodeURIComponent(cur)+'&recursive='+(rec?1:0));j=await r.json();}
  catch(e){j={items:[],error:'Server niet bereikbaar'};}
  document.getElementById('scanning').textContent='';
  if(j.error)show(j.error,'err');
  setItems(j.items||[],true);
}
function render(){
  const tb=document.getElementById('rows');tb.innerHTML='';
  document.getElementById('selAll').checked=false;
  if(!scanned||!items.length){
    tb.innerHTML='<tr><td colspan="5">'+(scanned?'Geen videobestanden gevonden in deze map.':'Kies een map en klik op "Scan deze map".')+'</td></tr>';
    document.getElementById('count').textContent='';
    document.getElementById('applyBtn').disabled=true;
    return;
  }
  let changed=0;
  items.forEach((it,i)=>{
    const tr=document.createElement('tr');
    const can=canRen(it);
    if(can)changed++;
    const rel=it.dir===cur?'':(cur&&it.dir.startsWith(cur+'/')?it.dir.slice(cur.length+1):(it.dir||''));
    const codec=(it.res?'<span class="tag v">'+esc(it.res)+'</span> ':'')+(it.vtag?'<span class="tag v">'+esc(it.vtag)+'</span>':'')+(it.atag?' <span class="tag a">'+esc(it.atag)+'</span>':'')+(it.extra||[]).map(e=>' <span class="tag a">'+esc(e)+'</span>').join('');
    tr.innerHTML='<td>'+(can?'<input type="checkbox" class="pick" data-i="'+i+'">':'')+'</td>'+
      '<td>'+(rel?'<div class="where">'+esc(rel)+'/</div>':'')+'<code>'+esc(it.name)+'</code>'+(it.sidecars||[]).map(n=>'<div class="side">+ '+esc(n)+'</div>').join('')+'</td>'+
      '<td>'+codec+'</td>'+
      '<td class="new">'+(it.new_name?esc(it.new_name)+(it.new_sidecars||[]).map(n=>'<div class="side">+ '+esc(n)+'</div>').join(''):'<span class="arrow">-</span>')+'</td>'+
      '<td>'+(it.error?'<span style="color:var(--err)">'+esc(it.error)+'</span>':can?'gereed':'ok')+'</td>';
    tb.appendChild(tr);
  });
  document.getElementById('count').textContent=items.length+' bestanden, '+changed+' te hernoemen';
  document.getElementById('applyBtn').disabled=changed===0;
}
function toggleAll(on){document.querySelectorAll('.pick').forEach(c=>c.checked=on);}
async function applyAll(){
  const idx=[...document.querySelectorAll('.pick')].filter(c=>c.checked).map(c=>+c.dataset.i);
  const paths=idx.length?idx.map(i=>items[i].path):items.filter(canRen).map(it=>it.path);
  if(!paths.length)return;
  document.getElementById('applyBtn').disabled=true;
  let j;
  try{const r=await fetch('/api/apply',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths})});j=await r.json();}
  catch(e){j={error:'Server niet bereikbaar'};}
  if(j.error)show(j.error,'err');
  else show(j.renamed+' films hernoemd'+(j.sidecars?' (+'+j.sidecars+' bijbehorende bestanden)':'')+(j.errors?', '+j.errors+' fouten':''),j.errors?'err':'ok');
  scan();
}
document.getElementById('browser').addEventListener('click',e=>{const a=e.target.closest('[data-go]');if(a)loadDirs(a.dataset.go);});
try{document.getElementById('rec').checked=localStorage.getItem('rec')!=='0';cur=localStorage.getItem('dir')||'';}catch(e){}
loadDirs(cur);
</script></body></html>"""


def ffprobe_streams(path: Path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None, "ffprobe niet gevonden in de container"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "stream=codec_name,codec_type,width,height:stream_disposition=attached_pic",
             "-of", "json", str(path)],
            capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout).get("streams", []), None
    except Exception as e:
        return None, str(e)


RES_RE = re.compile(r"\b(2160|1440|1080|720|576|480)p\b", re.IGNORECASE)
K4_RE = re.compile(r"\b(4K|UHD)\b", re.IGNORECASE)
SOURCE_RE = re.compile(
    r"\b(Blu-?Ray|BDRip|BRRip|WEB-?DL|WEBRip|HDTV|DVDRip|HDRip|REMUX)\b", re.IGNORECASE)
YEAR_RE = re.compile(r"(?<![0-9])(?:19|20)\d{2}(?![0-9])")
GROUP_RE = re.compile(r"-[A-Za-z0-9]+$")


def res_tag(width, height):
    """2160p/1080p/720p/576p/480p uit de echte beeldafmetingen (breedte en hoogte, hoogste wint)."""
    def by_w(w):
        return 2160 if w >= 3000 else 1080 if w >= 1800 else 720 if w >= 1200 else 576 if w >= 600 else 0
    def by_h(h):
        return 2160 if h >= 2000 else 1080 if h >= 1000 else 720 if h >= 700 else 576 if h >= 530 else 480 if h >= 400 else 0
    try:
        r = max(by_w(int(width or 0)), by_h(int(height or 0)))
    except (TypeError, ValueError):
        return None
    if r == 576 and int(height or 0) < 530:
        r = 480
    return f"{r}p" if r else None


def folder_year(name: str):
    """'Titanic (1997)' of 'Titanic.1997' -> '1997'."""
    m = re.search(r"\(((?:19|20)\d{2})\)", name) or re.search(r"(?:^|[.\s_-])((?:19|20)\d{2})$", name)
    return m.group(1) if m else None


def build_new_name(stem: str, vtag, atag, res=None, year=None) -> str:
    sep = " " if stem.count(" ") > stem.count(".") else "."

    def insert_before(st, pos, token):
        left, right = st[:pos], st[pos:]
        if not right:
            return left.rstrip(" .") + sep + token
        if right.startswith("-"):
            return left.rstrip(" .") + sep + token + right
        return left + token + sep + right

    def insert_after(st, end, token):
        return st[:end] + sep + token + st[end:]

    def res_anchor(st):
        m = RES_RE.search(st)
        if not m and res == "2160p":
            m = K4_RE.search(st)
        return m

    def pre_pos(st):
        m = SOURCE_RE.search(st)
        if m:
            return m.start()
        if vtag:
            m = re.search(r"\b" + re.escape(vtag) + r"\b", st)
            if m:
                return m.start()
        if YEAR_RE.search(st):
            m = GROUP_RE.search(st)
            if m:
                return m.start()
        return len(st)

    # 1) resolutie: corrigeren als er een (foute) staat, anders straks invoegen
    need_res = False
    if res:
        m = RES_RE.search(stem)
        if m:
            if m.group(0).lower() != res.lower():
                stem = stem[:m.start()] + res + stem[m.end():]
        elif not (res == "2160p" and K4_RE.search(stem)):
            need_res = True

    # 2) videocodec: bestaande tag vervangen
    had_v = False
    if vtag:
        for pat in OLD_VIDEO_PATTERNS:
            stem, n = pat.subn(vtag, stem)
            if n:
                had_v = True
                break
        if not had_v and re.search(r"\b" + re.escape(vtag) + r"\b", stem):
            had_v = True

    # 3) ontbrekend jaar (uit mapnaam) en resolutie invoegen
    tokens = []
    if year and not YEAR_RE.search(stem):
        tokens.append(year)
    if need_res:
        tokens.append(res)
    if tokens:
        anchor = None if need_res else res_anchor(stem)
        pos = anchor.start() if anchor else pre_pos(stem)
        stem = insert_before(stem, pos, sep.join(tokens))

    # 4) ontbrekende videocodec invoegen: na bron, anders na resolutie
    if vtag and not had_v:
        m = SOURCE_RE.search(stem) or res_anchor(stem)
        if m:
            stem = insert_after(stem, m.end(), vtag)
        else:
            stem = insert_before(stem, pre_pos(stem), vtag)

    # 5) audio: alleen een bestaande tag vervangen
    if atag:
        for pat in OLD_AUDIO_PATTERNS:
            stem, n = pat.subn(atag, stem)
            if n:
                break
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
            "vtag": None, "atag": None, "res": None, "extra": [], "error": err,
            "sidecars": [], "new_sidecars": [], "conflict": False}
    if not streams:
        return item
    videos = [s for s in streams if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic")]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if videos:
        item["vtag"] = VIDEO_TAGS.get((videos[0].get("codec_name") or "").lower())
        item["res"] = res_tag(videos[0].get("width"), videos[0].get("height"))
    acodecs = [s["codec_name"].lower() for s in audios if s.get("codec_name")]
    if acodecs:
        item["atag"] = AUDIO_TAGS.get(acodecs[0], acodecs[0].upper())
        item["extra"] = [AUDIO_TAGS.get(c, c.upper()) for c in acodecs[1:]]
    if not item["vtag"]:
        item["error"] = item["error"] or "geen videocodec gedetecteerd"
        return item
    new_stem = build_new_name(path.stem, item["vtag"], item["atag"],
                              item["res"], folder_year(path.parent.name))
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


def skip_dir(name: str) -> bool:
    return name in SKIP_DIRS or name.startswith(".")


def rel_of(p: Path) -> str:
    r = p.relative_to(MEDIA_DIR.resolve()).as_posix()
    return "" if r == "." else r


def resolve_dir(rel):
    """Map (relatief t.o.v. /media) veilig omzetten; alles buiten /media wordt geweigerd."""
    base = MEDIA_DIR.resolve()
    try:
        p = (base / (rel or "")).resolve()
        parts = p.relative_to(base).parts
    except (ValueError, OSError, TypeError):
        return None
    if not p.is_dir() or any(skip_dir(x) for x in parts):
        return None
    return p


def iter_videos(base: Path, recursive: bool):
    if recursive:
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if not skip_dir(d))
            for f in sorted(files):
                p = Path(root) / f
                if p.suffix.lower() in VIDEO_EXTS and p.is_file():
                    yield p
    else:
        for p in sorted(base.iterdir()):
            if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
                yield p


def safe_path(raw):
    """Resolve a client-supplied path; only allow video files inside MEDIA_DIR."""
    try:
        p = Path(raw).resolve()
        parts = p.relative_to(MEDIA_DIR.resolve()).parts
    except (ValueError, OSError, TypeError):
        return None
    if any(skip_dir(x) for x in parts[:-1]):
        return None
    if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
        return p
    return None


@app.route("/")
def index():
    return render_template_string(PAGE)


@app.route("/api/dirs")
def api_dirs():
    if not MEDIA_DIR.is_dir():
        return jsonify({"error": "/media bestaat niet in de container"})
    base = resolve_dir(request.args.get("path", ""))
    if base is None:
        return jsonify({"error": "map niet gevonden"})
    try:
        entries = sorted(base.iterdir())
    except OSError as e:
        return jsonify({"error": str(e)})
    dirs = [{"name": d.name, "rel": rel_of(d)}
            for d in entries if d.is_dir() and not skip_dir(d.name)]
    videos = sum(1 for f in entries if f.is_file() and f.suffix.lower() in VIDEO_EXTS)
    return jsonify({"path": rel_of(base), "dirs": dirs, "videos": videos})


@app.route("/api/scan")
def api_scan():
    with _lock:
        if not MEDIA_DIR.is_dir():
            return jsonify({"items": [], "error": "/media bestaat niet in de container"})
        base = resolve_dir(request.args.get("path", ""))
        if base is None:
            return jsonify({"items": [], "error": "map niet gevonden"})
        recursive = request.args.get("recursive", "1") != "0"
        items = []
        for p in iter_videos(base, recursive):
            it = scan_item(p)
            it["dir"] = rel_of(p.parent)
            items.append(it)
        return jsonify({"items": items})


@app.route("/api/apply", methods=["POST"])
def api_apply():
    """Rename exactly the given files (by path), plus their subtitles/nfo."""
    with _lock:
        body = request.get_json(silent=True) or {}
        paths = body.get("paths")
        if not isinstance(paths, list):
            return jsonify({"error": "geen bestanden opgegeven"}), 400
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
