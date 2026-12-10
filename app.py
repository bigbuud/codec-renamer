#!/usr/bin/env python3
"""
Codec Renamer Dashboard
Web UI (Flask) that scans video files, probes their ACTUAL codecs/resolution with
ffprobe, shows the proposed rename (incl. subtitles/nfo next to the film), and
renames on one click. Built for big libraries: folder picker, background scan with
progress, parallel probing and a persistent probe cache.

Designed to run in Docker on a NAS. See README.md / docker-compose.yml.
Requires: ffmpeg/ffprobe on PATH. Python 3.10+.
"""

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import segno
from flask import Flask, Response, jsonify, redirect, request, session
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash

MEDIA_DIR = Path("/media")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
WORKERS = max(1, int(os.environ.get("WORKERS", "4")))
VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".webm"}
# Synology-/systeemmappen: nooit scannen (o.a. @eaDir bevat SYNOPHOTO_FILM_M.mp4-voorbeelden)
SKIP_DIRS = {"@eaDir", "#recycle", "#snapshot", "@Recycle", "@tmp"}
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

RES_RE = re.compile(r"\b(2160|1440|1080|720|576|480)p\b", re.IGNORECASE)
K4_RE = re.compile(r"\b(4K|UHD)\b", re.IGNORECASE)
SOURCE_RE = re.compile(
    r"\b(Blu-?Ray|BDRip|BRRip|WEB-?DL|WEBRip|HDTV|DVDRip|HDRip|REMUX)\b", re.IGNORECASE)
YEAR_RE = re.compile(r"(?<![0-9])(?:19|20)\d{2}(?![0-9])")
GROUP_RE = re.compile(r"-[A-Za-z0-9]+$")
VTAG_RE = re.compile(r"\b(H264|H265|AV1|VP9|VP8|MPEG2|MPEG4|VC1)\b", re.IGNORECASE)

app = Flask(__name__)
_lock = threading.Lock()          # serialiseert hernoem-acties


# ----------------------------------------------------------------------------
# Beveiliging: wachtwoord + 2FA (TOTP, Google Authenticator) voor gebruik achter een proxy
# ----------------------------------------------------------------------------
AUTH_DISABLED = os.environ.get("AUTH_DISABLED", "") == "1"
AUTH_USER = os.environ.get("AUTH_USER", "admin")
AUTH_PASSWORD = os.environ.get("AUTH_PASSWORD", "")
AUTH_PASSWORD_HASH = os.environ.get("AUTH_PASSWORD_HASH", "")
SESSION_HOURS = max(1, int(os.environ.get("SESSION_HOURS", "12")))
ISSUER = "Codec Renamer"

if os.environ.get("TRUST_PROXY", "1") == "1":
    # achter Nginx Proxy Manager: echte client-IP en https uit de X-Forwarded-* headers
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


def _load_secret_key():
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    f = DATA_DIR / "secret.key"
    try:
        if f.exists():
            return f.read_text().strip()
        key = secrets.token_hex(32)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        f.write_text(key)
        f.chmod(0o600)
        return key
    except OSError:
        return secrets.token_hex(32)       # sessies vervallen dan bij een herstart


class _Sessions(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):      # 'Secure'-cookie zodra de verbinding https is
        return request.is_secure


app.session_interface = _Sessions()
app.secret_key = _load_secret_key()
app.config.update(SESSION_COOKIE_NAME="codec_session", SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=SESSION_HOURS))


def _valid_b32(v: str) -> bool:
    try:
        base64.b32decode(v + "=" * (-len(v) % 8), casefold=True)
        return len(v) >= 16
    except Exception:  # noqa: BLE001
        return False


_totp_file = DATA_DIR / "totp.secret"
_totp_secret = os.environ.get("TOTP_SECRET", "").replace(" ", "").upper() or None
if _totp_secret and not _valid_b32(_totp_secret):
    print("WAARSCHUWING: TOTP_SECRET is geen geldige base32-code, genegeerd.", file=sys.stderr)
    _totp_secret = None
if not _totp_secret:
    try:
        _totp_secret = _totp_file.read_text().strip().upper() or None
    except OSError:
        _totp_secret = None
_last_counter = [0]               # voorkomt dat dezelfde code twee keer werkt


def totp_secret():
    return _totp_secret


def totp_at(secret_b32: str, counter: int, digits: int = 6) -> str:
    """RFC 6238 / RFC 4226 (HMAC-SHA1, 30 seconden)."""
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8), casefold=True)
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def verify_totp(secret_b32: str, code: str, window: int = 1) -> bool:
    code = re.sub(r"\s", "", code or "")
    if not (code.isdigit() and len(code) == 6):
        return False
    now = int(time.time() // 30)
    for off in range(-window, window + 1):
        c = now + off
        if hmac.compare_digest(totp_at(secret_b32, c), code):
            if c <= _last_counter[0]:
                return False              # code al gebruikt
            _last_counter[0] = c
            return True
    return False


def new_totp_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def otpauth_uri(secret: str) -> str:
    q = urllib.parse.quote
    return f"otpauth://totp/{q(ISSUER)}:{q(AUTH_USER)}?secret={secret}&issuer={q(ISSUER)}"


def qr_img_tag(uri: str) -> str:
    """Scherpe PNG (geen SVG-schaling): pixel-exact, dus goed scanbaar op elk scherm."""
    import io
    qr = segno.make(uri, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=6, border=4, dark="#000000", light="#ffffff")
    w, h = qr.symbol_size(scale=6, border=4)
    data = base64.b64encode(buf.getvalue()).decode()
    return (f"<img alt='QR-code voor je authenticator-app' width='{w}' height='{h}' "
            f"src='data:image/png;base64,{data}'>")


def save_totp(secret: str) -> bool:
    global _totp_secret
    _totp_secret = secret
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _totp_file.write_text(secret)
        _totp_file.chmod(0o600)
        return True
    except OSError:
        return False


def auth_configured() -> bool:
    return bool(AUTH_PASSWORD or AUTH_PASSWORD_HASH)


def check_password(pw: str) -> bool:
    if AUTH_PASSWORD_HASH:
        try:
            return check_password_hash(AUTH_PASSWORD_HASH, pw)
        except Exception:  # noqa: BLE001
            return False
    return hmac.compare_digest(AUTH_PASSWORD.encode(), pw.encode())


# --- brute-force bescherming: per IP 5 mislukte pogingen en globaal 30 per 15 minuten
_fails = {}
_fails_lock = threading.Lock()
_RL = (("ip", 5), ("*", 30))


def _keys():
    return {"ip": request.remote_addr or "?", "*": "*"}


def blocked_for() -> int:
    now = time.time()
    with _fails_lock:
        for kind, _ in _RL:
            e = _fails.get(_keys()[kind])
            if e and e["until"] > now:
                return int(e["until"] - now) + 1
    return 0


def note_fail():
    now = time.time()
    with _fails_lock:
        if len(_fails) > 2000:
            for k in [k for k, e in _fails.items() if now - e["first"] > 3600 and e["until"] < now]:
                del _fails[k]
        for kind, limit in _RL:
            e = _fails.setdefault(_keys()[kind], {"n": 0, "first": now, "until": 0})
            if now - e["first"] > 900 and e["until"] < now:
                e.update(n=0, first=now)
            e["n"] += 1
            if e["n"] >= limit:
                e.update(until=now + 900, n=0, first=now)
    time.sleep(0.4)                       # vertraagt raden


def note_ok():
    with _fails_lock:
        _fails.pop(_keys()["ip"], None)


AUTH_CSS = """
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,sans-serif;background:#0f1115;color:#e6e8ee;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}
.box{background:#171a21;border:1px solid #232838;border-radius:12px;padding:28px;width:100%;max-width:380px}
h1{font-size:18px;margin:0 0 18px}label{display:block;font-size:13px;color:#8b93a7;margin:12px 0 4px}
input{width:100%;background:#0a0c10;border:1px solid #232838;color:#e6e8ee;padding:10px;border-radius:8px;font-size:15px}
button{margin-top:18px;width:100%;background:#5b8cff;border:0;color:#fff;padding:11px;border-radius:8px;font-size:15px;cursor:pointer}
.err{background:#2c1518;color:#e05d5d;padding:9px 12px;border-radius:8px;margin-bottom:12px;font-size:14px}
.note{color:#8b93a7;font-size:13px;margin-top:14px}code{background:#0a0c10;padding:2px 6px;border-radius:4px;word-break:break-all}
.qr{background:#fff;border-radius:10px;padding:8px;display:flex;justify-content:center;margin:12px 0}.qr img{max-width:100%;height:auto;image-rendering:pixelated;display:block}
"""


def auth_page(title: str, body: str, status: int = 200) -> Response:
    out = ("<!doctype html><html lang='nl'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<title>{html.escape(title)}</title><style>{AUTH_CSS}</style></head>"
           f"<body><div class='box'>{body}</div></body></html>")
    return Response(out, status=status, mimetype="text/html")


def err_html(err: str) -> str:
    return f"<div class='err'>{html.escape(err)}</div>" if err else ""


@app.before_request
def _auth_gate():
    p = request.path
    if p == "/healthz" or AUTH_DISABLED:
        return None
    if not auth_configured():
        return auth_page("Niet ingesteld", (
            "<h1>🔒 Beveiliging niet ingesteld</h1>"
            "<p>Stel in je compose-bestand <code>AUTH_PASSWORD</code> in (en eventueel "
            "<code>AUTH_USER</code>) en start de container opnieuw.</p>"
            "<p class='note'>Alleen op een vertrouwd netwerk zonder login: zet "
            "<code>AUTH_DISABLED=1</code>.</p>"), 503)
    if p in ("/login", "/setup-2fa", "/logout") or session.get("auth"):
        return None
    if p.startswith("/api/"):
        return jsonify({"error": "niet ingelogd"}), 401
    return redirect("/login")


@app.after_request
def _security_headers(r):
    r.headers.setdefault("X-Frame-Options", "DENY")
    r.headers.setdefault("X-Content-Type-Options", "nosniff")
    r.headers.setdefault("Referrer-Policy", "no-referrer")
    r.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    if request.path.startswith("/api/") or request.path in ("/", "/login", "/setup-2fa"):
        r.headers["Cache-Control"] = "no-store"
    return r


@app.route("/healthz")
def healthz():
    return "ok"


@app.route("/login", methods=["GET", "POST"])
def login():
    if AUTH_DISABLED or session.get("auth"):
        return redirect("/")
    err = ""
    secret = totp_secret()
    if request.method == "POST":
        wait = blocked_for()
        if wait:
            err = f"Te veel pogingen. Probeer het over {wait // 60 + 1} minuten opnieuw."
        else:
            u = request.form.get("username", "").strip()
            ok = hmac.compare_digest(u.encode(), AUTH_USER.encode())
            ok = check_password(request.form.get("password", "")) and ok
            if ok and secret:
                ok = verify_totp(secret, request.form.get("code", ""))
            if ok:
                note_ok()
                session.clear()
                session.permanent = True
                if secret:
                    session["auth"] = True
                    return redirect("/")
                session["enroll"] = True
                return redirect("/setup-2fa")
            note_fail()
            err = "Onjuiste gegevens of code."
    code_field = ("<label>Code uit je authenticator-app</label>"
                  "<input name='code' inputmode='numeric' autocomplete='one-time-code' "
                  "maxlength='7' placeholder='123456' required>") if secret else ""
    note = "" if secret else ("<p class='note'>2FA is nog niet ingesteld. Na het inloggen koppel je "
                              "je authenticator-app met een QR-code.</p>")
    return auth_page("Inloggen", (
        "<h1>🎬 Codec Renamer</h1>" + err_html(err) +
        "<form method='post' action='/login'>"
        "<label>Gebruikersnaam</label><input name='username' autocomplete='username' required autofocus>"
        "<label>Wachtwoord</label><input name='password' type='password' autocomplete='current-password' required>"
        + code_field + "<button type='submit'>Inloggen</button></form>" + note))


@app.route("/setup-2fa", methods=["GET", "POST"])
def setup_2fa():
    if not session.get("enroll"):
        return redirect("/login")
    if totp_secret():                       # intussen al ingesteld
        session.pop("enroll", None)
        return redirect("/login")
    # het te koppelen geheim zit in de (ondertekende) sessie: blijft kloppen bij herstart/meerdere tabbladen
    secret = session.get("pending_secret")
    if not secret or not _valid_b32(secret):
        secret = session["pending_secret"] = new_totp_secret()
    err = ""
    if request.method == "POST":
        wait = blocked_for()
        if wait:
            err = f"Te veel pogingen. Probeer het over {wait // 60 + 1} minuten opnieuw."
        elif verify_totp(secret, request.form.get("code", "")):
            note_ok()
            saved = save_totp(secret)
            session.pop("pending_secret", None)
            session.pop("enroll", None)
            session["auth"] = True
            if saved:
                return redirect("/")
            return auth_page("2FA actief", (
                "<h1>✅ 2FA is actief</h1><p>Let op: de code kon niet blijvend worden opgeslagen "
                "(koppel een schrijfbare map aan <code>/data</code>). Zet anders deze regel in je "
                "compose-bestand, anders moet je na een herstart opnieuw koppelen:</p>"
                f"<p><code>TOTP_SECRET={html.escape(secret)}</code></p>"
                "<p><a href='/' style='color:#8db0ff'>Doorgaan</a></p>"))
        else:
            note_fail()
            err = ("Onjuiste code. Controleer of de tijd op je telefoon automatisch staat ingesteld "
                   "(servertijd nu: " + time.strftime("%H:%M:%S", time.gmtime()) + " UTC) en of je de "
                   "nieuwste code gebruikt.")
    uri = otpauth_uri(secret)
    grouped = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    return auth_page("2FA instellen", (
        "<h1>🔐 2FA instellen</h1>" + err_html(err) +
        "<p>Scan deze QR-code met Google Authenticator (of Microsoft Authenticator, Aegis, 2FAS, ...) "
        "en vul daarna de 6-cijferige code in.</p>"
        f"<div class='qr'>{qr_img_tag(uri)}</div>"
        f"<p class='note'>Op je telefoon zelf? <a href='{html.escape(uri)}' style='color:#8db0ff'>Open in je authenticator-app</a>.</p>"
        f"<p class='note'>Lukt scannen niet? Kies in de app &ldquo;Voer een setup-sleutel in&rdquo;, "
        f"type {html.escape(ISSUER)} als naam, deze sleutel: <code>{html.escape(grouped)}</code> "
        "en kies <b>Tijdgebonden</b>.</p>"
        "<form method='post' action='/setup-2fa'><label>Code uit de app</label>"
        "<input name='code' inputmode='numeric' autocomplete='one-time-code' maxlength='7' "
        "placeholder='123456' required autofocus><button type='submit'>Bevestigen</button></form>"))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok": True})



# ----------------------------------------------------------------------------
# Probe-cache (sqlite in /data; valt terug op geheugen als /data niet schrijfbaar is)
# ----------------------------------------------------------------------------
CACHE_VERSION = 1


class ProbeCache:
    def __init__(self):
        self.lock = threading.Lock()
        self.mem = {}
        self.db = None
        self.pending = 0
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(str(DATA_DIR / "probe-cache.sqlite"),
                                      check_same_thread=False)
            self.db.execute("CREATE TABLE IF NOT EXISTS probe (path TEXT PRIMARY KEY, "
                            "size INTEGER, mtime INTEGER, v INTEGER, data TEXT)")
            self.db.commit()
        except Exception:
            self.db = None

    @property
    def persistent(self):
        return self.db is not None

    def get(self, path, size, mtime):
        with self.lock:
            if self.db:
                row = self.db.execute(
                    "SELECT size, mtime, v, data FROM probe WHERE path=?", (path,)).fetchone()
                if row and row[0] == size and row[1] == mtime and row[2] == CACHE_VERSION:
                    return json.loads(row[3])
                return None
            e = self.mem.get(path)
            if e and e[0] == size and e[1] == mtime:
                return e[2]
            return None

    def put(self, path, size, mtime, data):
        with self.lock:
            if self.db:
                self.db.execute("INSERT OR REPLACE INTO probe VALUES (?,?,?,?,?)",
                                (path, size, mtime, CACHE_VERSION, json.dumps(data)))
                self.pending += 1
                if self.pending >= 200:
                    self.db.commit()
                    self.pending = 0
            else:
                self.mem[path] = (size, mtime, data)

    def rename(self, old, new):
        with self.lock:
            if self.db:
                self.db.execute("DELETE FROM probe WHERE path=?", (new,))
                self.db.execute("UPDATE probe SET path=? WHERE path=?", (new, old))
                self.pending += 1
            elif old in self.mem:
                self.mem[new] = self.mem.pop(old)

    def commit(self):
        with self.lock:
            if self.db:
                try:
                    self.db.commit()
                except sqlite3.Error:
                    pass
                self.pending = 0


cache = ProbeCache()


# ----------------------------------------------------------------------------
# Pagina
# ----------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Codec Renamer Dashboard</title>
<style>
:root{--bg:#0f1115;--card:#171a21;--fg:#e6e8ee;--mut:#8b93a7;--ok:#39c07d;--warn:#e6b455;--err:#e05d5d;--acc:#5b8cff}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;font:15px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;gap:16px;padding:14px 22px;background:var(--card);border-bottom:1px solid #232838;position:sticky;top:0;z-index:2}
header h1{font-size:18px;margin:0;flex:1}
button{background:var(--acc);border:0;color:#fff;padding:9px 16px;border-radius:8px;font-size:14px;cursor:pointer}
button.ghost{background:#242a3a}button:disabled{opacity:.5;cursor:default}
input[type=search]{background:#0a0c10;border:1px solid #232838;color:var(--fg);padding:7px 10px;border-radius:8px;font-size:14px;min-width:200px}
main{padding:22px;max-width:1400px;margin:auto}
.browser{background:var(--card);border-radius:10px;padding:14px 16px;margin-bottom:16px}
.crumbs{margin-bottom:10px;font-size:14px;color:var(--mut)}
.crumbs a{color:#8db0ff;cursor:pointer}
.tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:10px}
.letters{display:flex;gap:4px;flex-wrap:wrap}
.chip{background:#1c2130;color:var(--fg);padding:3px 9px;border-radius:6px;font-size:12px}
.chip.on{background:var(--acc)}
.dirs{max-height:320px;overflow:auto;border:1px solid #232838;border-radius:8px;margin-bottom:12px;background:#0f1218}
.dirrow{display:flex;align-items:center;justify-content:space-between;padding:3px 10px;border-bottom:1px solid #181c26;font-size:14px}
.dirrow:hover{background:#171c28}
.dirrow label{flex:1;cursor:pointer;word-break:break-all}
.dirrow a{cursor:pointer;color:#8db0ff;padding:0 8px;font-size:18px}
.scanbar{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.progress{background:var(--card);border-radius:10px;padding:12px 16px;margin-bottom:16px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
progress{width:260px;height:14px}
.bar{display:flex;gap:14px;align-items:center;margin-bottom:14px;flex-wrap:wrap}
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
.status{padding:10px 14px;border-radius:8px;margin-bottom:12px;display:none;white-space:pre-wrap}
.status.ok{display:block;background:#12291f;color:var(--ok)}
.status.err{display:block;background:#2c1518;color:var(--err)}
.footer{color:var(--mut);font-size:13px;margin-top:16px}
</style></head><body>
<header><h1>🎬 Codec Renamer Dashboard</h1>
@@LOGOUT@@<button onclick="applyAll()" id="applyBtn" disabled>Alles hernoemen</button></header>
<main>
<div id="status" class="status"></div>
<div class="browser">
  <div class="crumbs" id="crumbs"></div>
  <div class="tools">
    <input id="dirfilter" type="search" placeholder="filter mappen..." oninput="applyDirFilter()">
    <span id="letters" class="letters"></span>
  </div>
  <div class="tools">
    <button class="ghost" onclick="selectVisible()">Selecteer zichtbare</button>
    <button class="ghost" onclick="clearSel()">Wis selectie</button>
    <span class="count" id="selcount"></span>
  </div>
  <div class="dirs" id="dirs"></div>
  <div class="scanbar">
    <button id="scanSel" onclick="startScan('sel')">Scan selectie</button>
    <button id="scanAll" class="ghost" onclick="startScan('all')">Scan alles in deze map</button>
    <label><input type="checkbox" id="rec" checked> ondermappen meenemen</label>
    <label><input type="checkbox" id="direct"> <span id="directlbl">bestanden direct in deze map</span></label>
  </div>
  <div class="count" id="cachenote" style="margin-top:8px"></div>
</div>
<div class="progress" id="progbox" hidden>
  <progress id="prog" value="0" max="1"></progress>
  <span id="progtxt"></span>
  <button class="ghost" id="cancelBtn" onclick="cancelScan()">Annuleren</button>
</div>
<div class="bar">
  <label><input type="checkbox" id="onlychg" checked onchange="shown=300;render()"> alleen te hernoemen</label>
  <input id="q" type="search" placeholder="zoek in resultaten..." oninput="shown=300;render()">
  <label><input type="checkbox" id="selAll" onchange="toggleAll(this.checked)"> selecteer alles</label>
  <span class="count" id="count"></span>
</div>
<table><thead><tr><th></th><th>Huidige bestandsnaam</th><th>Gedetecteerd</th><th>Nieuwe naam</th><th>Status</th></tr></thead>
<tbody id="rows"></tbody></table>
<div id="more" style="margin-top:12px" hidden><button class="ghost" onclick="shown+=300;render()">Toon meer</button></div>
<p class="footer">Dry-run weergave: niets wordt hernoemd tot je op "Alles hernoemen" klikt.
Geselecteerde rijen worden meegepakt; zonder selectie worden alle getoonde, wijzigbare films hernoemd (je krijgt eerst een bevestiging).</p>
</main>
<script>
const _fetch=window.fetch.bind(window);window.fetch=async(...a)=>{const r=await _fetch(...a);if(r.status===401){location.href='/login';}return r;};
async function logout(){try{await fetch('/logout',{method:'POST'});}catch(e){}location.href='/login';}
let cur='',dirs=[],dirLower=[],dirLetter=[],selDirs=new Set(),letter='';
let items=[],pathIdx={},picked=new Set(),job='',since=0,timer=null,shown=300,running=false;
const $=id=>document.getElementById(id);
function esc(t){return String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function msg(text,cls){const s=$('status');s.className='status '+cls;s.textContent=text;}
function canRen(it){return it.new_name&&it.new_name!==it.name&&!it.conflict;}
function letterOf(n){const c=n.normalize('NFD').charAt(0).toUpperCase();if(c>='A'&&c<='Z')return c;if(c>='0'&&c<='9')return '0-9';return '#';}
function fmt(s){s=Math.round(s);const m=Math.floor(s/60);return m+':'+String(s%60).padStart(2,'0');}

async function loadDirs(rel){
  let j;
  try{const r=await fetch('/api/dirs?path='+encodeURIComponent(rel));j=await r.json();}
  catch(e){msg('Server niet bereikbaar','err');return;}
  if(j.error){if(rel)return loadDirs('');msg(j.error,'err');return;}
  cur=j.path;dirs=j.dirs;selDirs=new Set();letter='';$('dirfilter').value='';
  dirLower=dirs.map(d=>d.name.toLowerCase());dirLetter=dirs.map(d=>letterOf(d.name));
  try{localStorage.setItem('dir',cur);}catch(e){}
  $('cachenote').textContent=j.cache?'Cache: bewaard in /data (een volgende scan is veel sneller)':'Cache: alleen tijdelijk, koppel een map aan /data voor een blijvende cache';
  $('directlbl').textContent='bestanden direct in deze map ('+j.videos+')';
  $('direct').checked=!dirs.length&&j.videos>0;
  const parts=cur?cur.split('/'):[];
  let c='<a data-go="">/media</a>';
  parts.forEach((p,i)=>{c+=' › <a data-go="'+esc(parts.slice(0,i+1).join('/'))+'">'+esc(p)+'</a>';});
  $('crumbs').innerHTML=c;
  renderLetters();
  $('dirs').innerHTML=dirs.length?dirs.map((d,i)=>'<div class="dirrow"><label><input type="checkbox" data-i="'+i+'"> '+esc(d.name)+'</label><a data-go="'+esc(d.rel)+'" title="open deze map">›</a></div>').join(''):'<div class="dirrow"><span class="count">geen submappen</span></div>';
  updSel();
}
function renderLetters(){
  const set=new Set(dirLetter);
  const order=[...set].sort((a,b)=>(a==='#')-(b==='#')||(a==='0-9')-(b==='0-9')||a.localeCompare(b));
  $('letters').innerHTML=order.length>1?['<button class="chip'+(letter?'':' on')+'" data-letter="">alle</button>'].concat(order.map(L=>'<button class="chip'+(letter===L?' on':'')+'" data-letter="'+L+'">'+L+'</button>')).join(''):'';
}
function applyDirFilter(){
  const q=$('dirfilter').value.trim().toLowerCase(),rows=$('dirs').children;
  for(let i=0;i<rows.length;i++){
    if(!dirs[i])continue;
    rows[i].hidden=!((!q||dirLower[i].indexOf(q)>=0)&&(!letter||dirLetter[i]===letter));
  }
}
function selectVisible(){
  const rows=$('dirs').children;
  for(let i=0;i<rows.length;i++){
    if(!dirs[i]||rows[i].hidden)continue;
    selDirs.add(i);const cb=rows[i].querySelector('input');if(cb)cb.checked=true;
  }
  updSel();
}
function clearSel(){selDirs=new Set();document.querySelectorAll('#dirs input').forEach(c=>c.checked=false);updSel();}
function updSel(){
  $('selcount').textContent=selDirs.size+' van '+dirs.length+' mappen geselecteerd';
  $('scanSel').textContent='Scan selectie ('+selDirs.size+')';
}

function setRunning(on){
  running=on;
  $('scanSel').disabled=on;$('scanAll').disabled=on;
  $('progbox').hidden=!on&&!$('progtxt').textContent;
  $('cancelBtn').hidden=!on;
}
function resetResults(){items=[];pathIdx={};picked=new Set();since=0;shown=300;render();}
async function startScan(mode){
  const rec=$('rec').checked;
  try{localStorage.setItem('rec',rec?'1':'0');}catch(e){}
  let targets=[];
  if(mode==='all')targets=[{path:cur,recursive:true}];
  else{
    selDirs.forEach(i=>targets.push({path:dirs[i].rel,recursive:rec}));
    if($('direct').checked)targets.push({path:cur,recursive:false});
  }
  if(!targets.length){msg('Selecteer eerst een of meer mappen, of kies "Scan alles in deze map".','err');return;}
  $('status').className='status';
  let j;
  try{const r=await fetch('/api/scan/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({targets})});j=await r.json();}
  catch(e){msg('Server niet bereikbaar','err');return;}
  if(j.error){msg(j.error,'err');if(j.job){job='';poll();}return;}
  job=j.job;resetResults();$('progtxt').textContent='map(pen) doorzoeken...';
  setRunning(true);poll();
}
async function cancelScan(){try{await fetch('/api/scan/cancel',{method:'POST'});}catch(e){}}
function schedule(ms){clearTimeout(timer);timer=setTimeout(poll,ms);}
async function poll(){
  let j;
  try{const r=await fetch('/api/scan/status?job='+encodeURIComponent(job)+'&since='+since);j=await r.json();}
  catch(e){schedule(2000);return;}
  if(!j.job){setRunning(false);return;}
  if(j.job!==job){job=j.job;items=[];pathIdx={};picked=new Set();since=0;}
  j.items.forEach(it=>{pathIdx[it.path]=items.length;items.push(it);});
  since=j.next;
  const active=j.state==='listing'||j.state==='scanning';
  let t;
  if(j.state==='listing')t='map(pen) doorzoeken...';
  else{
    t=j.done+' van '+j.total+' films gescand'+(j.cached?' ('+j.cached+' uit cache)':'');
    if(active&&j.done>20&&j.elapsed>3){t+=' · nog ca. '+fmt((j.total-j.done)/(j.done/j.elapsed));}
    if(!active)t=(j.state==='done'?'Klaar: ':j.state==='cancelled'?'Geannuleerd: ':'Fout: '+(j.error||'')+' ')+t+' in '+fmt(j.elapsed);
  }
  $('progtxt').textContent=t;
  $('prog').max=Math.max(j.total,1);$('prog').value=j.done;
  $('progbox').hidden=false;
  setRunning(active);
  render();
  if(active||j.next<j.count)schedule(j.next<j.count?80:700);
}

function visible(){
  const only=$('onlychg').checked,q=$('q').value.trim().toLowerCase(),out=[];
  for(let i=0;i<items.length;i++){
    const it=items[i];
    if(only&&!(canRen(it)||it.error))continue;
    if(q&&(it.name+' '+(it.dir||'')+' '+(it.new_name||'')).toLowerCase().indexOf(q)<0)continue;
    out.push(i);
  }
  return out;
}
function render(){
  const tb=$('rows'),vis=visible();
  let changed=0;for(const it of items)if(canRen(it))changed++;
  const slice=vis.slice(0,shown);
  tb.innerHTML=slice.map(i=>{
    const it=items[i],can=canRen(it);
    const rel=it.dir===cur?'':(cur&&it.dir&&it.dir.startsWith(cur+'/')?it.dir.slice(cur.length+1):(it.dir||''));
    const codec=(it.res?'<span class="tag v">'+esc(it.res)+'</span> ':'')+(it.vtag?'<span class="tag v">'+esc(it.vtag)+'</span>':'')+(it.atag?' <span class="tag a">'+esc(it.atag)+'</span>':'')+(it.extra||[]).map(e=>' <span class="tag a">'+esc(e)+'</span>').join('');
    return '<tr><td>'+(can?'<input type="checkbox" class="pick" data-i="'+i+'"'+(picked.has(i)?' checked':'')+'>':'')+'</td>'+
      '<td>'+(rel?'<div class="where">'+esc(rel)+'/</div>':'')+'<code>'+esc(it.name)+'</code>'+(it.sidecars||[]).map(n=>'<div class="side">+ '+esc(n)+'</div>').join('')+'</td>'+
      '<td>'+codec+'</td>'+
      '<td class="new">'+(it.new_name?esc(it.new_name)+(it.new_sidecars||[]).map(n=>'<div class="side">+ '+esc(n)+'</div>').join(''):'<span class="arrow">-</span>')+'</td>'+
      '<td>'+(it.error?'<span style="color:var(--err)">'+esc(it.error)+'</span>':can?'gereed':'ok')+'</td></tr>';
  }).join('');
  if(!items.length)tb.innerHTML='<tr><td colspan="5">Kies mappen en klik op "Scan selectie", of "Scan alles in deze map".</td></tr>';
  else if(!vis.length)tb.innerHTML='<tr><td colspan="5">Niets te tonen met dit filter.</td></tr>';
  $('more').hidden=vis.length<=shown;
  $('count').textContent=items.length?items.length+' films gescand, '+changed+' te hernoemen, '+vis.length+' getoond':'';
  $('applyBtn').disabled=changed===0;
}
function toggleAll(on){
  for(const i of visible()){if(on&&canRen(items[i]))picked.add(i);else picked.delete(i);}
  render();
}
async function applyAll(){
  let idxs=[...picked].filter(i=>items[i]&&canRen(items[i]));
  if(!idxs.length)idxs=visible().filter(i=>canRen(items[i]));
  if(!idxs.length)return;
  const side=idxs.reduce((n,i)=>n+(items[i].sidecars||[]).length,0);
  if(!confirm(idxs.length+' films hernoemen'+(side?' (+'+side+' bijbehorende bestanden)':'')+'?'))return;
  $('applyBtn').disabled=true;
  let ren=0,sc=0,err=0,failed=[],reasons={};
  for(let k=0;k<idxs.length;k+=200){
    const chunk=idxs.slice(k,k+200);
    msg('Bezig... '+Math.min(k+200,idxs.length)+' van '+idxs.length,'ok');
    let j;
    try{const r=await fetch('/api/apply',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paths:chunk.map(i=>items[i].path)})});j=await r.json();}
    catch(e){err+=chunk.length;continue;}
    if(j.error){msg(j.error,'err');break;}
    ren+=j.renamed;sc+=j.sidecars;err+=j.errors;failed=failed.concat(j.failed||[]);Object.keys(j.reasons||{}).forEach(k=>{reasons[k]=(reasons[k]||0)+j.reasons[k];});
    (j.updated||[]).forEach(u=>{const ix=pathIdx[u.old];if(ix!==undefined){items[ix]=u.item;delete pathIdx[u.old];pathIdx[u.item.path]=ix;}});
  }
  picked=new Set();render();
  let t=ren+' films hernoemd'+(sc?' (+'+sc+' bijbehorende bestanden)':'')+(err?', '+err+' fouten':'');
  if(err)t+='\n'+Object.keys(reasons).map(k=>reasons[k]+'x '+k).join('\n');
  if(failed.length)t+='\n'+failed.slice(0,5).map(f=>f.name+': '+f.reason).join('\n')+(failed.length>5?'\n...':'');
  msg(t,err?'err':'ok');
}
function go(e){const a=e.target.closest('[data-go]');if(a)loadDirs(a.dataset.go);}
$('crumbs').addEventListener('click',go);
$('dirs').addEventListener('click',go);
$('dirs').addEventListener('change',e=>{const i=e.target.dataset.i;if(i===undefined)return;if(e.target.checked)selDirs.add(+i);else selDirs.delete(+i);updSel();});
$('letters').addEventListener('click',e=>{const b=e.target.closest('[data-letter]');if(!b)return;letter=(b.dataset.letter===letter)?'':b.dataset.letter;renderLetters();applyDirFilter();});
$('rows').addEventListener('change',e=>{const i=e.target.dataset.i;if(i===undefined)return;if(e.target.checked)picked.add(+i);else picked.delete(+i);});
try{$('rec').checked=localStorage.getItem('rec')!=='0';cur=localStorage.getItem('dir')||'';}catch(e){}
loadDirs(cur).then(()=>{render();poll();});
</script></body></html>"""


# ----------------------------------------------------------------------------
# ffprobe + naamgeving
# ----------------------------------------------------------------------------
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


def res_tag(width, height):
    """2160p/1080p/720p/576p/480p uit de echte beeldafmetingen (breedte en hoogte, hoogste wint)."""
    def by_w(w):
        return 2160 if w >= 3000 else 1080 if w >= 1800 else 720 if w >= 1200 else 576 if w >= 600 else 0

    def by_h(h):
        return 2160 if h >= 2000 else 1080 if h >= 1000 else 720 if h >= 700 else 576 if h >= 530 else 480 if h >= 400 else 0
    try:
        w, h = int(width or 0), int(height or 0)
    except (TypeError, ValueError):
        return None
    r = max(by_w(w), by_h(h))
    if r == 576 and h < 530:
        r = 480
    return f"{r}p" if r else None


def has_year(stem: str) -> bool:
    """Staat er al een jaartal in de naam? Een getal helemaal vooraan (film '1917') telt als titel."""
    return any(m.start() > 0 for m in YEAR_RE.finditer(stem))


def folder_year(name: str):
    """'Titanic (1997)' of 'Titanic.1997' -> '1997'."""
    m = re.search(r"\(((?:19|20)\d{2})\)", name) or re.search(r"(?:^|[.\s_-])((?:19|20)\d{2})$", name)
    return m.group(1) if m else None


def dotify_after_title(stem: str) -> str:
    """'12 Years a Slave 2013 1080p H265' -> '12 Years a Slave.2013.1080p.H265'.
    De titel behoudt zijn spaties; alles vanaf jaar/resolutie/bron/codec wordt met punten verbonden."""
    if " " not in stem:
        return stem
    tech = [m.start() for m in (RES_RE.search(stem), K4_RE.search(stem), SOURCE_RE.search(stem),
                                VTAG_RE.search(stem), *(p.search(stem) for p in OLD_VIDEO_PATTERNS))
            if m and m.start() > 0]
    t = min(tech) if tech else None
    years = [m.start() for m in YEAR_RE.finditer(stem)
             if m.start() > 0 and (t is None or m.start() < t)]
    pos = years[-1] if years else t
    if pos is None:
        return stem
    if stem[pos - 1] in "([":
        pos -= 1
    title = stem[:pos].rstrip(" .-_")
    rest = stem[pos:].strip()
    rest = re.sub(r"\s[+&]\s", " ", rest)          # losse '+' / '&' tussen woorden
    rest = re.sub(r"[()\[\]{}]", " ", rest)         # haakjes om jaar/tags weg, inhoud blijft
    rest = re.sub(r"\s+", ".", rest.strip())
    return title + "." + rest if title and rest else stem


def build_new_name(stem: str, vtag, atag, res=None, year=None) -> str:
    def insert_before(st, pos, token):
        left, right = st[:pos], st[pos:]
        if not right:
            return left.rstrip(" .") + "." + token
        if right.startswith("-"):
            return left.rstrip(" .") + "." + token + right
        return left + token + "." + right

    def insert_after(st, end, token):
        return st[:end] + "." + token + st[end:]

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
        spans = []
        for pat in OLD_VIDEO_PATTERNS:
            for m in pat.finditer(stem):
                spans.append((m.start(), m.end()))
        spans.sort()
        kept = []
        for sp in spans:                      # overlappende treffers negeren
            if not kept or sp[0] >= kept[-1][1]:
                kept.append(sp)
        for i in range(len(kept) - 1, -1, -1):   # van achter naar voren, indexen blijven kloppen
            st, en = kept[i]
            if i == 0:
                stem = stem[:st] + vtag + stem[en:]          # eerste tag -> juiste codec
            else:
                if st > 0 and stem[st - 1] in " .-_":
                    st -= 1
                stem = stem[:st] + stem[en:]                 # dubbele codec-tags weg
        had_v = bool(kept) or bool(re.search(r"\b" + re.escape(vtag) + r"\b", stem))

    # 3) ontbrekend jaar (uit mapnaam) en resolutie invoegen
    tokens = []
    if year and not has_year(stem):
        tokens.append(year)
    if need_res:
        tokens.append(res)
    if tokens:
        anchor = None if need_res else res_anchor(stem)
        pos = anchor.start() if anchor else pre_pos(stem)
        stem = insert_before(stem, pos, ".".join(tokens))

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

    # 6) titel met spaties + punten vanaf jaar/resolutie/codec
    stem = dotify_after_title(stem)
    stem = re.sub(r"\.{2,}", ".", stem).strip(". -_")
    return stem


# ----------------------------------------------------------------------------
# Mappen, ondertitels, scan van 1 bestand
# ----------------------------------------------------------------------------
def dir_info(d: Path, memo=None):
    """(owners, namen) van een map: owners = {video-stam: [bijbehorende ondertitel/nfo-bestanden]}."""
    if memo is not None and d in memo:
        return memo[d]
    stems, sides, names = set(), [], set()
    try:
        with os.scandir(d) as it:
            for e in it:
                names.add(e.name)
                if not e.is_file():
                    continue
                ext = os.path.splitext(e.name)[1].lower()
                if ext in VIDEO_EXTS:
                    stems.add(os.path.splitext(e.name)[0])
                elif ext in SIDECAR_EXTS:
                    sides.append(e.name)
    except OSError:
        pass
    owners = {}
    for name in sorted(sides):
        # langste video-stam die als 'stam.' aan het begin van de naam staat
        best = None
        for i, ch in enumerate(name):
            if ch == "." and name[:i] in stems:
                best = name[:i]
        if best is not None:
            owners.setdefault(best, []).append(name)
    info = (owners, names)
    if memo is not None:
        memo[d] = info
    return info


def sidecars_of(path: Path, memo=None):
    """Bijbehorende bestanden (ondertitels, nfo) van een video in dezelfde map.

    'Film.mkv' -> 'Film.srt', 'Film.nl.srt', 'Film.en.forced.srt', 'Film.nfo'.
    Heeft de map ook 'Film.Extended.mkv', dan hoort 'Film.Extended.nl.srt' bij die film.
    """
    owners, _ = dir_info(path.parent, memo)
    return [path.parent / n for n in owners.get(path.stem, [])]


def probe_summary(path: Path, size: int, mtime: int):
    cached = cache.get(str(path), size, mtime)
    if cached is not None:
        return cached, True
    streams, err = ffprobe_streams(path)
    sm = {"vtag": None, "atag": None, "res": None, "extra": [], "error": err}
    if streams:
        videos = [s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")]
        audios = [s for s in streams if s.get("codec_type") == "audio"]
        if videos:
            sm["vtag"] = VIDEO_TAGS.get((videos[0].get("codec_name") or "").lower())
            sm["res"] = res_tag(videos[0].get("width"), videos[0].get("height"))
        acodecs = [s["codec_name"].lower() for s in audios if s.get("codec_name")]
        if acodecs:
            sm["atag"] = AUDIO_TAGS.get(acodecs[0], acodecs[0].upper())
            sm["extra"] = [AUDIO_TAGS.get(c, c.upper()) for c in acodecs[1:]]
    if err is None:
        cache.put(str(path), size, mtime, sm)
    return sm, False


def scan_item(path: Path, memo=None, stats=None) -> dict:
    item = {"path": str(path), "name": path.name, "new_name": None, "vtag": None,
            "atag": None, "res": None, "extra": [], "error": None,
            "sidecars": [], "new_sidecars": [], "conflict": False}
    try:
        st = path.stat()
    except OSError as e:
        item["error"] = str(e)
        return item
    sm, hit = probe_summary(path, st.st_size, st.st_mtime_ns)
    if hit and stats is not None:
        stats.cached += 1
    for k in ("vtag", "atag", "res", "extra", "error"):
        item[k] = sm[k]
    if not item["vtag"]:
        item["error"] = item["error"] or "geen videocodec gedetecteerd"
        return item
    new_stem = build_new_name(path.stem, item["vtag"], item["atag"],
                              item["res"], folder_year(path.parent.name))
    target = path.with_name(new_stem + path.suffix)
    item["new_name"] = target.name if target != path else None
    if item["new_name"]:
        sides = sidecars_of(path, memo)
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
                if os.path.splitext(f)[1].lower() in VIDEO_EXTS:
                    p = Path(root) / f
                    if p.is_file():
                        yield p
    else:
        try:
            names = sorted(e.name for e in os.scandir(base) if e.is_file())
        except OSError:
            return
        for f in names:
            if os.path.splitext(f)[1].lower() in VIDEO_EXTS:
                yield base / f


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


# ----------------------------------------------------------------------------
# Scan-job op de achtergrond
# ----------------------------------------------------------------------------
class ScanJob:
    def __init__(self):
        self.id = uuid.uuid4().hex[:12]
        self.state = "listing"       # listing -> scanning -> done | cancelled | error
        self.total = 0
        self.done = 0
        self.cached = 0
        self.items = []
        self.index = {}
        self.error = None
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.started = time.time()
        self.finished = None

    def add(self, item):
        with self.lock:
            self.index[item["path"]] = len(self.items)
            self.items.append(item)
            self.done = len(self.items)


JOB = None
JOB_LOCK = threading.Lock()


def run_job(job: ScanJob, targets):
    try:
        files = []
        for rel, rec in targets:
            if job.cancel.is_set():
                break
            base = resolve_dir(rel)
            if base is not None:
                files.extend(iter_videos(base, rec))
        files = list(dict.fromkeys(files))
        job.total = len(files)
        job.state = "scanning"
        memo = {}

        def work(p):
            if job.cancel.is_set():
                return None
            it = scan_item(p, memo, job)
            it["dir"] = rel_of(p.parent)
            return it

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for it in pool.map(work, files):
                if it is not None:
                    job.add(it)
        job.state = "cancelled" if job.cancel.is_set() else "done"
    except Exception as e:  # noqa: BLE001
        job.state = "error"
        job.error = str(e)
    finally:
        job.finished = time.time()
        cache.commit()


def patch_job(updated):
    job = JOB
    if not job:
        return
    with job.lock:
        for u in updated:
            idx = job.index.pop(u["old"], None)
            if idx is not None:
                job.items[idx] = u["item"]
                job.index[u["item"]["path"]] = idx


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@app.route("/")
def index():
    btn = "" if AUTH_DISABLED else '<button class="ghost" onclick="logout()">Uitloggen</button>\n'
    return PAGE.replace("@@LOGOUT@@", btn)


@app.route("/api/dirs")
def api_dirs():
    if not MEDIA_DIR.is_dir():
        return jsonify({"error": "/media bestaat niet in de container"})
    base = resolve_dir(request.args.get("path", ""))
    if base is None:
        return jsonify({"error": "map niet gevonden"})
    dirs, videos = [], 0
    try:
        with os.scandir(base) as it:
            for e in it:
                if e.is_dir():
                    if not skip_dir(e.name):
                        dirs.append({"name": e.name, "rel": rel_of(base / e.name)})
                elif e.is_file() and os.path.splitext(e.name)[1].lower() in VIDEO_EXTS:
                    videos += 1
    except OSError as e:
        return jsonify({"error": str(e)})
    dirs.sort(key=lambda d: d["name"].lower())
    return jsonify({"path": rel_of(base), "dirs": dirs, "videos": videos,
                    "cache": cache.persistent})


@app.route("/api/scan/start", methods=["POST"])
def api_scan_start():
    global JOB
    if not MEDIA_DIR.is_dir():
        return jsonify({"error": "/media bestaat niet in de container"})
    raw = (request.get_json(silent=True) or {}).get("targets")
    if not isinstance(raw, list) or not raw:
        return jsonify({"error": "geen mappen opgegeven"}), 400
    targets = [(t.get("path", ""), bool(t.get("recursive", True)))
               for t in raw[:50000]
               if isinstance(t, dict) and isinstance(t.get("path", ""), str)]
    with JOB_LOCK:
        if JOB and JOB.state in ("listing", "scanning"):
            return jsonify({"error": "Er loopt al een scan", "job": JOB.id}), 409
        JOB = ScanJob()
        threading.Thread(target=run_job, args=(JOB, targets), daemon=True).start()
        return jsonify({"job": JOB.id})


@app.route("/api/scan/status")
def api_scan_status():
    job = JOB
    if job is None:
        return jsonify({"job": None})
    try:
        since = int(request.args.get("since", "0"))
    except ValueError:
        since = 0
    if request.args.get("job", "") != job.id:
        since = 0
    with job.lock:
        chunk = job.items[since:since + 500]
        count = len(job.items)
    end = job.finished or time.time()
    return jsonify({"job": job.id, "state": job.state, "total": job.total,
                    "done": job.done, "cached": job.cached, "count": count,
                    "next": since + len(chunk), "items": chunk, "error": job.error,
                    "elapsed": round(end - job.started, 1)})


@app.route("/api/scan/cancel", methods=["POST"])
def api_scan_cancel():
    if JOB:
        JOB.cancel.set()
    return jsonify({"ok": True})


@app.route("/api/apply", methods=["POST"])
def api_apply():
    """Rename exactly the given files (by path), plus their subtitles/nfo."""
    with _lock:
        paths = (request.get_json(silent=True) or {}).get("paths")
        if not isinstance(paths, list):
            return jsonify({"error": "geen bestanden opgegeven"}), 400
        renamed = side_renamed = errors = 0
        failed, updated, reasons = [], [], {}
        for raw in paths:
            p = safe_path(raw)
            if not p:
                errors += 1
                failed.append({"name": str(raw)[-80:], "reason": "bestand niet gevonden of niet toegestaan"})
                continue
            item = scan_item(p)
            if not item["new_name"]:
                continue
            if item["conflict"]:
                errors += 1
                reasons["doelnaam bestaat al"] = reasons.get("doelnaam bestaat al", 0) + 1
                failed.append({"name": item["name"], "reason": "doelnaam bestaat al"})
                continue
            pairs = [(p, p.with_name(item["new_name"]))]
            pairs += [(p.parent / old, p.parent / new)
                      for old, new in zip(item["sidecars"], item["new_sidecars"])]
            done = []
            try:
                for src, dst in pairs:
                    src.rename(dst)
                    done.append((src, dst))
            except OSError as e:
                # alles of niets: draai al gedane hernoemingen terug
                for src, dst in reversed(done):
                    try:
                        dst.rename(src)
                    except OSError:
                        pass
                errors += 1
                if isinstance(e, PermissionError):
                    reason = (f"geen schrijfrechten op de map (container draait als "
                              f"{os.getuid()}:{os.getgid()}): {p.parent.name}")
                    reasons["geen schrijfrechten op de map"] = reasons.get("geen schrijfrechten op de map", 0) + 1
                else:
                    reason = str(e)
                    reasons["andere fout"] = reasons.get("andere fout", 0) + 1
                failed.append({"name": item["name"], "reason": reason})
                continue
            renamed += 1
            side_renamed += len(pairs) - 1
            target = pairs[0][1]
            cache.rename(str(p), str(target))
            fresh = scan_item(target)
            fresh["dir"] = rel_of(target.parent)
            updated.append({"old": str(p), "item": fresh})
        cache.commit()
        patch_job(updated)
        return jsonify({"renamed": renamed, "sidecars": side_renamed, "errors": errors,
                        "failed": failed[:50], "reasons": reasons, "updated": updated})


def _cli():
    """docker exec -it codec-renamer python app.py hash-password | new-totp"""
    cmd = sys.argv[1]
    if cmd == "hash-password":
        import getpass
        from werkzeug.security import generate_password_hash
        pw = getpass.getpass("Wachtwoord: ")
        print("\nAUTH_PASSWORD_HASH=" + generate_password_hash(pw))
        print("(zet in een compose-bestand elke $ dubbel: $$)")
    elif cmd == "new-totp":
        sec = new_totp_secret()
        uri = otpauth_uri(sec)
        segno.make(uri, error="m").terminal(compact=True)
        print("TOTP_SECRET=" + sec)
        print(uri)
    else:
        print("Gebruik: python app.py [hash-password | new-totp]")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        _cli()
    else:
        # Dev only; the container runs waitress (see Dockerfile).
        app.run(host="0.0.0.0", port=8000)
