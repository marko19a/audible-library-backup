"""Audible Library Backup: a small local web app to back up the audiobooks you own.

Double-click to run. It opens your browser at a page served from your own
computer (127.0.0.1); nothing is sent anywhere except to Amazon/Audible.
"""
import json
import os
import pathlib
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from urllib.parse import parse_qs, urlparse

import click

APP_NAME = "AudibleLibraryBackup"
CONF_DIR = pathlib.Path(click.get_app_dir(APP_NAME))
os.environ["AUDIBLE_CONFIG_DIR"] = str(CONF_DIR)   # keep separate from any audible-cli setup

# When started as "<this program> --cli ...", act as audible-cli. This lets the
# bundled single-file app run the downloader without anything else installed.
PROGRESS_TAG = "@@PROGRESS"
AUDIO_SUFFIXES = (".aax", ".aaxc")

if len(sys.argv) > 1 and sys.argv[1] == "--cli":
    import audible_cli.downloader as _dl
    from audible_cli.cli import main as cli_main

    class _ReportingBar:
        """Stands in for audible-cli's terminal progress bar and prints
        machine-readable lines the app reads instead."""

        def __init__(self, destination, total, start=0):
            self.name, self.total, self.done, self._last = str(destination), total, start, 0.0

        def _emit(self, force=False):
            now = time.monotonic()
            if force or now - self._last >= 0.5:
                self._last = now
                print(f"{PROGRESS_TAG}\t{self.done}\t{self.total}\t{self.name}", flush=True)

        def __enter__(self):
            self._emit(force=True)
            return self

        def __exit__(self, *exc):
            self._emit(force=True)

        def update(self, n=1, *args, **kwargs):
            self.done += n
            self._emit()

        def close(self):
            pass

    _dl.get_progressbar = lambda destination, total, start=0: (
        _ReportingBar(destination, total, start) if total else _dl.DummyProgressBar())
    sys.argv = ["audible"] + sys.argv[2:]
    sys.exit(cli_main())

import audible  # noqa: E402
from audible.localization import Locale  # noqa: E402
from audible.login import build_oauth_url, create_code_verifier  # noqa: E402
from audible.register import register  # noqa: E402
from flask import Flask, jsonify, redirect, render_template_string, request, url_for  # noqa: E402

AUTH_FILE = CONF_DIR / "audible.json"
CONF_FILE = CONF_DIR / "config.toml"
SETTINGS_FILE = CONF_DIR / "settings.json"
DEFAULT_OUT_DIR = pathlib.Path.home() / "Audible Library"

MARKETS = [
    ("us", "United States (audible.com)"), ("uk", "United Kingdom (audible.co.uk)"),
    ("de", "Germany (audible.de)"), ("fr", "France (audible.fr)"),
    ("ca", "Canada (audible.ca)"), ("au", "Australia (audible.com.au)"),
    ("it", "Italy (audible.it)"), ("es", "Spain (audible.es)"),
    ("in", "India (audible.in)"), ("jp", "Japan (audible.co.jp)"),
]

app = Flask(__name__)
pending_login = {}
jobs = {}
jobs_lock = threading.Lock()
dl_slots = threading.Semaphore(3)
library_cache = []


# ---------------------------------------------------------------- helpers

def cli_command(*args):
    if getattr(sys, "frozen", False):          # packaged single-file app
        return [sys.executable, "--cli", *args]
    return [sys.executable, os.path.abspath(__file__), "--cli", *args]


def system_env():
    """Environment for running system programs (xdg-open, zenity...). The packaged
    Linux app points LD_LIBRARY_PATH at its bundled libraries, which can break them."""
    env = dict(os.environ)
    if getattr(sys, "frozen", False) and platform.system() == "Linux":
        orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if orig is None:
            env.pop("LD_LIBRARY_PATH", None)
        else:
            env["LD_LIBRARY_PATH"] = orig
    return env


def ffmpeg_exe():
    """The ffmpeg that ships inside the packaged app, or the system one."""
    if getattr(sys, "frozen", False):
        name = "ffmpeg.exe" if platform.system() == "Windows" else "ffmpeg"
        bundled = pathlib.Path(getattr(sys, "_MEIPASS", "")) / name
        if bundled.exists():
            return str(bundled)
    return "ffmpeg"


def load_auth():
    if AUTH_FILE.exists():
        return audible.Authenticator.from_file(AUTH_FILE)
    return None


def get_out_dir():
    try:
        path = json.loads(SETTINGS_FILE.read_text()).get("out_dir")
        if path:
            return pathlib.Path(path).expanduser()
    except (OSError, ValueError):
        pass
    return DEFAULT_OUT_DIR


def set_out_dir(path):
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps({"out_dir": str(path)}))


def safe_dirname(name, fallback):
    """A folder-name version of a book title that's valid on all platforms."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    return name[:150] or fallback


def book_folder(asin, title=""):
    return get_out_dir() / safe_dirname(title, asin)


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def find_audio_files(asin, title=""):
    """Audio files of a book: its folder first, then older layouts (flat / asin folder),
    matched by a normalized title prefix so books downloaded before per-book folders
    are still found."""
    out_dir = get_out_dir()
    for folder in (book_folder(asin, title), out_dir / asin):
        found = sorted(folder.glob("*.aax")) + sorted(folder.glob("*.aaxc"))
        if found:
            return found
    prefix = _norm(title)[:20]
    if prefix:
        for f in sorted(out_dir.glob("*.aax")) + sorted(out_dir.glob("*.aaxc")):
            if _norm(f.stem).startswith(prefix):
                return [f]
    return []


def write_cli_config(country_code):
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    CONF_FILE.write_text(
        'title = "Audible Config File"\n\n[APP]\nprimary_profile = "default"\n\n'
        f'[profile.default]\nauth_file = "audible.json"\ncountry_code = "{country_code}"\n'
    )


def fetch_library(auth):
    items, page = [], 1
    with audible.Client(auth=auth) as client:
        while True:
            resp = client.get("1.0/library", num_results=1000, page=page,
                              response_groups="product_desc,contributors,media,product_attrs")
            batch = resp.get("items", [])
            items.extend(batch)
            if len(batch) < 1000:
                break
            page += 1
    out = [{
        "asin": it.get("asin"),
        "title": it.get("title") or "?",
        "authors": ", ".join(a.get("name", "") for a in it.get("authors") or []),
        "runtime": it.get("runtime_length_min") or 0,
        "cover": (it.get("product_images") or {}).get("500", ""),
    } for it in items]
    out.sort(key=lambda x: x["title"].lower())
    return out


def run_download(asin, title=""):
    folder = book_folder(asin, title)
    folder.mkdir(parents=True, exist_ok=True)
    cmd = cli_command("download", "--asin", asin, "--aax-fallback",
                      "--cover", "--cover-size", "1215", "--chapter", "--pdf",
                      "--no-confirm", "--no-progress", "--ignore-errors",
                      "-o", str(folder))
    flags = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0
    log = []
    with dl_slots:
        with jobs_lock:
            jobs[asin] = {"status": "downloading", "log": "", "done": 0, "total": 0, "speed": 0}
        last = None                      # (time, bytes) of the previous progress report
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                creationflags=flags)
        for line in proc.stdout:
            if line.startswith(PROGRESS_TAG):
                try:
                    _, done, total, name = line.rstrip("\n").split("\t", 3)
                except ValueError:
                    continue
                if name.lower().endswith(AUDIO_SUFFIXES):     # ignore cover/PDF progress
                    done, total, now = int(done), int(total), time.monotonic()
                    with jobs_lock:
                        job = jobs[asin]
                        if last and now > last[0] and done >= last[1]:
                            current = (done - last[1]) / (now - last[0])
                            # smooth it so the numbers don't jump around
                            job["speed"] = current if not job["speed"] else 0.3 * current + 0.7 * job["speed"]
                        job.update(done=done, total=total)
                    last = (now, done)
            else:
                log.append(line)
        proc.wait()
    with jobs_lock:
        jobs[asin] = {"status": "done" if proc.returncode == 0 else "error",
                      "log": "".join(log)[-2000:]}


def start_download(asin, title=""):
    with jobs_lock:
        if jobs.get(asin, {}).get("status") in ("queued", "downloading"):
            return
        jobs[asin] = {"status": "queued", "log": ""}
    threading.Thread(target=run_download, args=(asin, title), daemon=True).start()


CONVERT_FORMATS = {
    "m4a": {"ext": "m4a", "codec": ["-c:a", "copy"]},
    "mp3": {"ext": "mp3", "codec": ["-c:a", "libmp3lame", "-b:a", "128k"]},
}


def get_activation_bytes():
    auth = load_auth()
    if not auth:
        raise RuntimeError("not signed in")
    return auth.get_activation_bytes()


def decrypt_options(src, activation_bytes):
    """ffmpeg input options that unlock one downloaded audio file."""
    if src.suffix.lower() == ".aax":
        return ["-activation_bytes", activation_bytes]
    voucher = src.with_suffix(".voucher")
    if not voucher.exists():
        raise RuntimeError(f"{voucher.name} is missing; download the book again")
    lic = json.loads(voucher.read_text(encoding="utf-8"))["content_license"]["license_response"]
    return ["-audible_key", lic["key"], "-audible_iv", lic["iv"]]


def run_convert(asin, fmt, title=""):
    from ffmpy import FFmpeg

    aax_files = find_audio_files(asin, title)
    if not aax_files:
        with jobs_lock:
            jobs[asin] = {"status": "error", "log": f"No .aax files found for this book in {get_out_dir()}"}
        return

    # .aax files are unlocked with the account's activation bytes; .aaxc files with
    # the key and iv from the .voucher file saved next to them.
    ab = None
    if any(f.suffix.lower() == ".aax" for f in aax_files):
        try:
            ab = get_activation_bytes()
        except Exception as e:  # noqa: BLE001
            with jobs_lock:
                jobs[asin] = {"status": "error", "log": f"Could not get activation bytes: {e}"}
            return

    with jobs_lock:
        jobs[asin] = {"status": "converting", "log": "", "done": 0, "total": len(aax_files)}

    fmt_cfg = CONVERT_FORMATS[fmt]
    for i, src in enumerate(aax_files, 1):
        dst = src.with_suffix("." + fmt_cfg["ext"])
        if dst.exists():
            with jobs_lock:
                jobs[asin].update(done=i)
            continue
        try:
            decrypt = decrypt_options(src, ab)
        except Exception as e:  # noqa: BLE001
            with jobs_lock:
                jobs[asin].update(status="error", log=f"Can't unlock {src.name}: {e}")
            return
        ffmpeg = FFmpeg(
            executable=ffmpeg_exe(),
            global_options=["-y"],
            inputs={str(src): decrypt},
            outputs={str(dst): ["-vn", *fmt_cfg["codec"]]},
        )
        flags = subprocess.CREATE_NO_WINDOW if platform.system() == "Windows" else 0
        try:
            ffmpeg.run(stderr=subprocess.PIPE, creationflags=flags)
            err_text = ""
        except Exception as e:  # noqa: BLE001
            err_text = str(e)
        with jobs_lock:
            jobs[asin].update(done=i)
        if err_text:
            with jobs_lock:
                jobs[asin].update(status="error", log=err_text[-500:])
            return

    with jobs_lock:
        jobs[asin] = {"status": "done", "log": f"Converted to .{fmt_cfg['ext']}"}


@app.route("/api/convert", methods=["POST"])
def api_convert():
    data = request.json or {}
    asin = data.get("asin")
    fmt = data.get("format", "m4a")
    title = data.get("title") or next(
        (b["title"] for b in library_cache if b["asin"] == asin), "")
    if not asin:
        return jsonify(error="asin required"), 400
    if fmt not in CONVERT_FORMATS:
        return jsonify(error=f"format must be one of {list(CONVERT_FORMATS)}"), 400
    with jobs_lock:
        if jobs.get(asin, {}).get("status") == "converting":
            return jsonify(error="already converting"), 409
        jobs[asin] = {"status": "converting", "log": "", "done": 0, "total": 0}
    threading.Thread(target=run_convert, args=(asin, fmt, title), daemon=True).start()
    return jsonify(ok=True)


def open_folder(path):
    path.mkdir(parents=True, exist_ok=True)
    system = platform.system()
    if system == "Windows":
        os.startfile(path)  # noqa: S606
    elif system == "Darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)], env=system_env())



# ---------------------------------------------------------------- routes

def render_page(body, **ctx):
    return render_template_string(PAGE.replace("{{ body|safe }}", body), **ctx)


@app.before_request
def only_this_computer():
    """Refuse requests that other websites open in the browser might send here."""
    host = request.host.split(":")[0]
    if host not in ("127.0.0.1", "localhost"):
        return "Forbidden", 403
    origin = request.headers.get("Origin")
    if request.method == "POST" and origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
        return "Forbidden", 403
    return None


@app.route("/")
def index():
    if not load_auth():
        return redirect(url_for("login"))
    return render_page(LIBRARY_BODY, out_dir=str(get_out_dir()))


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "GET":
        return jsonify(out_dir=str(get_out_dir()))
    path = (request.json or {}).get("out_dir", "").strip()
    if not path:
        return jsonify(error="Please enter a folder path"), 400
    folder = pathlib.Path(path).expanduser()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / ".write-test"
        probe.write_text("")
        probe.unlink()
    except OSError as e:
        return jsonify(error=f"Can't use that folder: {e}"), 400
    set_out_dir(folder)
    return jsonify(out_dir=str(folder))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST" and "market" in request.form:
        market = request.form["market"]
        loc = Locale(market)
        verifier = create_code_verifier()
        oauth_url, serial = build_oauth_url(
            country_code=loc.country_code, domain=loc.domain,
            market_place_id=loc.market_place_id, code_verifier=verifier)
        pending_login.update(verifier=verifier, serial=serial, market=market)
        return render_page(LOGIN_STEP2, oauth_url=oauth_url)

    if request.method == "POST" and "response_url" in request.form:
        try:
            if not pending_login:
                raise ValueError("please start again from step 1")
            q = parse_qs(urlparse(request.form["response_url"].strip()).query)
            if "openid.oa2.authorization_code" not in q:
                raise ValueError("that doesn't look like the right address. Copy the whole "
                                 "address of the 'Page not found' tab and try again")
            code = q["openid.oa2.authorization_code"][0]
            loc = Locale(pending_login["market"])
            reg = register(authorization_code=code, code_verifier=pending_login["verifier"],
                           domain=loc.domain, serial=pending_login["serial"])
            auth = audible.Authenticator()
            auth.locale = loc
            auth._update_attrs(with_username=False, **reg)
            CONF_DIR.mkdir(parents=True, exist_ok=True)
            auth.to_file(AUTH_FILE, encryption=False)
            AUTH_FILE.chmod(0o600)
            write_cli_config(pending_login["market"])
            pending_login.clear()
            return redirect(url_for("index"))
        except Exception as e:  # noqa: BLE001
            error = f"Sign-in didn't work: {e}"

    return render_page(LOGIN_STEP1, markets=MARKETS, error=error)


@app.route("/logout", methods=["POST"])
def logout():
    auth = load_auth()
    if auth:
        try:
            auth.deregister_device()
        except Exception:  # noqa: BLE001
            pass
    AUTH_FILE.unlink(missing_ok=True)
    CONF_FILE.unlink(missing_ok=True)
    library_cache.clear()
    return redirect(url_for("login"))


@app.route("/api/library")
def api_library():
    auth = load_auth()
    if not auth:
        return jsonify(error="not signed in"), 401
    try:
        if not library_cache or request.args.get("refresh"):
            library_cache[:] = fetch_library(auth)
            auth.to_file(AUTH_FILE, encryption=False)
        for b in library_cache:
            b["downloaded"] = bool(find_audio_files(b["asin"], b["title"]))
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 500
    return jsonify(library_cache)


@app.route("/api/download", methods=["POST"])
def api_download():
    for item in request.json.get("asins", []):
        if isinstance(item, dict):
            start_download(item.get("asin"), item.get("title", ""))
        else:
            start_download(item)
    return jsonify(ok=True)


@app.route("/api/status")
def api_status():
    with jobs_lock:
        return jsonify(jobs)


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder():
    open_folder(get_out_dir())
    return jsonify(ok=True)


@app.route("/api/quit", methods=["POST"])
def api_quit():
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return jsonify(ok=True)


# ---------------------------------------------------------------- pages

PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Audible Library Backup</title>
<style>
 :root{--accent:#e8870e}
 body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;max-width:900px;margin:0 auto;padding:2rem 1rem;color:#222;background:#fafafa;line-height:1.5}
 h1{font-size:1.6rem;margin:.2rem 0 1rem} .card{background:#fff;border:1px solid #e5e5e5;border-radius:12px;padding:1.5rem;margin-bottom:1rem}
 button,select,input{font:inherit;padding:.6rem 1rem;border-radius:8px;border:1px solid #bbb}
 button{cursor:pointer;background:#fff} button.big{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600;padding:.8rem 1.4rem}
 a.big{display:inline-block;background:var(--accent);color:#fff;font-weight:600;padding:.8rem 1.4rem;border-radius:8px;text-decoration:none}
 input[type=text]{width:100%;box-sizing:border-box} .err{background:#fdecea;color:#8a1c1c;padding:.8rem 1rem;border-radius:8px}
 .muted{color:#666;font-size:.92rem} .step{display:flex;gap:1rem;margin:1.2rem 0}
 .num{flex:none;width:2rem;height:2rem;border-radius:50%;background:var(--accent);color:#fff;display:flex;align-items:center;justify-content:center;font-weight:700}
 .book{display:flex;align-items:center;gap:1rem;padding:.6rem 0;border-bottom:1px solid #eee}
 .book img{width:56px;height:56px;object-fit:cover;border-radius:6px;background:#eee}
 .book .info{flex:1;min-width:0} .badge{font-size:.85rem;font-weight:600;min-width:7rem;text-align:right}
  .done{color:#1a7f37} .error{color:#b00020;cursor:help} .downloading,.queued,.converting{color:var(--accent)}
 .bar{height:8px;background:#eee;border-radius:4px;overflow:hidden;margin-top:.35rem}
 .bar>div{height:100%;background:var(--accent);transition:width .5s}
 .bar.indet>div{width:30%!important;animation:slide 1.2s infinite ease-in-out}
 @keyframes slide{from{margin-left:-30%}to{margin-left:100%}}
 #overall{display:none;margin-top:1rem} #overall .bar{height:12px}
 .toolbar{display:flex;gap:.6rem;flex-wrap:wrap;align-items:center} .spacer{flex:1}
 #search{flex:1;min-width:200px}
</style></head><body>
<h1>📚 Audible Library Backup</h1>
{{ body|safe }}
</body></html>"""

LOGIN_STEP1 = """
<div class="card">
 {% if error %}<p class="err">{{ error }}</p>{% endif %}
 <p>This app saves a copy of the audiobooks you own to your computer.
    First, connect it to your Audible account.</p>
 <form method="post">
  <p><b>Which Audible store do you use?</b></p>
  <p><select name="market">{% for code, label in markets %}<option value="{{ code }}">{{ label }}</option>{% endfor %}</select></p>
  <p><button class="big">Next →</button></p>
 </form>
</div>"""

LOGIN_STEP2 = """
<div class="card">
 <div class="step"><div class="num">1</div><div>
   <p><a class="big" href="{{ oauth_url }}" target="_blank" rel="noopener">Open Amazon sign-in</a></p>
   <p class="muted">A new tab opens on Amazon's own website. Sign in there as usual.
   Your password goes only to Amazon, never to this app.</p></div></div>
 <div class="step"><div class="num">2</div><div>
   <p>When you're done, Amazon shows a page saying <b>"Looking for something?"</b> or <b>"Page not found"</b>.
   <b>That's normal and means it worked.</b></p>
   <p>Click that tab's address bar, select the whole address (Ctrl+A, or ⌘A on a Mac), and copy it (Ctrl+C, or ⌘C).</p></div></div>
 <div class="step"><div class="num">3</div><div style="flex:1">
   <p>Come back to this tab and paste the address here:</p>
   <form method="post">
    <p><input type="text" name="response_url" placeholder="Paste here (Ctrl+V or ⌘V)" required autofocus></p>
    <p><button class="big">Connect my account</button></p>
   </form></div></div>
 <p class="muted"><a href="/login">← Start over</a></p>
</div>"""

LIBRARY_BODY = """
<div class="card">
 <div class="toolbar">
  <button class="big" onclick="dlAll()">⬇ Download all books</button>
  <button onclick="api('/api/open-folder')">📂 Open download folder</button>
  <span class="spacer"></span>
  <form method="post" action="/logout" style="margin:0"><button title="Disconnects this app from your Amazon account">Sign out</button></form>
  <button onclick="quitApp()">Quit</button>
 </div>
  <p class="muted" id="summary">Loading your library…</p>
  <div id="overall"><span id="overall-text" class="muted"></span><div class="bar"><div id="overall-fill" style="width:0"></div></div></div>
  <div class="toolbar" style="margin-top:1rem">
   <b style="white-space:nowrap">Download folder:</b>
   <input type="text" id="outdir" value="{{ out_dir }}" style="flex:1;min-width:200px">
   <button onclick="saveDir()">Change</button>
  </div>
  <p class="muted">Each book gets its own folder. Books you've already downloaded are skipped,
  so it's safe to click "Download all" again later to fetch new purchases.</p>
 </div>
<div class="card">
 <div class="toolbar"><input id="search" type="search" placeholder="Search your books…" oninput="render()">
  <button onclick="load(true)">↻ Refresh</button></div>
 <div id="list"></div>
</div>
<script>
let lib = [], status = {};
const LABEL = {queued:'Waiting…', downloading:'Downloading…', converting:'Converting…', done:'✓ Saved', error:'⚠ Failed'};
async function api(url, body){ return fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body||{})}); }
function esc(s){ const d=document.createElement('div'); d.textContent=s; return d.innerHTML; }
async function load(refresh){
  document.getElementById('summary').textContent = 'Loading your library…';
  const r = await fetch('/api/library' + (refresh ? '?refresh=1' : ''));
  if(r.status === 401){ location = '/login'; return; }
  const data = await r.json();
  if(data.error){ document.getElementById('summary').textContent = 'Could not load library: ' + data.error; return; }
  lib = data; render(); poll();
}
function render(){
  const q = document.getElementById('search').value.toLowerCase();
  const shown = lib.filter(b => (b.title + ' ' + b.authors).toLowerCase().includes(q));
  document.getElementById('list').innerHTML = shown.map(b => {
    const j = status[b.asin] || {};
    const mark = j.status ? badge(j) : (b.downloaded ? '✓ On disk' : '');
    const markClass = j.status || (b.downloaded ? 'done' : '');
    return `<div class="book"><img src="${b.cover}" alt="">
      <div class="info"><b>${esc(b.title)}</b><br><span class="muted">${esc(b.authors)} · ${(b.runtime/60).toFixed(1)} h</span>${progressBar(j)}${j.status === 'error' && j.log ? `<br><span class="muted" style="color:#b00020">${esc(j.log)}</span>` : ''}</div>
      <span class="badge ${markClass}" title="${esc(j.log||'')}">${mark}</span>
      <button onclick="dlAsin('${b.asin}')">Download</button>
      <select id="fmt-${b.asin}"><option value="m4a">M4A</option><option value="mp3">MP3</option></select>
      <button onclick="convert('${b.asin}')">Convert</button></div>`;
  }).join('');
  const done = Object.values(status).filter(j => j.status === 'done').length;
  const active = Object.values(status).filter(j => ['queued','downloading','converting'].includes(j.status)).length;
  const onDisk = lib.filter(b => b.downloaded).length;
  document.getElementById('summary').textContent =
    `${lib.length} books in your library · ${onDisk} on disk` + (active ? ` · ${active} in progress` : '') + (done ? ` · ${done} saved this session` : '');
}
function fmtSpeed(b){ return b >= 1048576 ? (b/1048576).toFixed(1) + ' MB/s' : Math.round(b/1024) + ' KB/s'; }
function fmtTime(sec){
  if(!isFinite(sec) || sec <= 0) return '';
  sec = Math.round(sec);
  const h = Math.floor(sec/3600), m = Math.floor(sec%3600/60), s = sec%60;
  if(h) return `${h} h ${m} min`;
  if(m) return `${m} min${m < 10 && s ? ' ' + s + ' s' : ''}`;
  return `${s} s`;
}
function etaText(remaining, speed){ const t = speed > 0 ? fmtTime(remaining / speed) : ''; return t ? `about ${t} left` : ''; }
function mb(n){ return (n/1048576).toFixed(0) + ' MB'; }
function pct(j){ return j.total ? Math.min(100, j.done / j.total * 100) : 0; }
function badge(j){
  if(j.status === 'downloading' && j.total) return Math.floor(pct(j)) + '%';
  return LABEL[j.status] || '';
}
function progressBar(j){
  if(j.status === 'converting'){
    if(!j.total) return '<div class="bar indet"><div></div></div><span class="muted">Getting ready…</span>';
    return `<div class="bar"><div style="width:${pct(j)}%"></div></div><span class="muted">File ${j.done} of ${j.total}</span>`;
  }
  if(j.status !== 'downloading') return '';
  if(!j.total) return '<div class="bar indet"><div></div></div><span class="muted">Getting ready…</span>';
  const extra = j.speed > 0 ? ` · ${fmtSpeed(j.speed)} · ${etaText(j.total - j.done, j.speed)}` : '';
  return `<div class="bar"><div style="width:${pct(j)}%"></div></div><span class="muted">${mb(j.done)} of ${mb(j.total)}${extra}</span>`;
}
function renderOverall(){
  const js = Object.values(status);
  const active = js.some(j => ['queued','downloading','converting'].includes(j.status));
  const box = document.getElementById('overall');
  if(js.length < 2 || !active){ box.style.display = 'none'; return; }
  const finished = js.filter(j => j.status === 'done' || j.status === 'error').length;
  const partial = js.filter(j => j.status === 'downloading').reduce((a, j) => a + pct(j) / 100, 0);
  const p = (finished + partial) / js.length * 100;
  box.style.display = 'block';
  document.getElementById('overall-fill').style.width = p + '%';
  // Speed = all active downloads together. Books not started yet are guessed
  // at the average size of the ones whose size is known.
  const running = js.filter(j => j.status === 'downloading');
  const speed = running.reduce((a, j) => a + (j.speed || 0), 0);
  const known = running.filter(j => j.total);
  const avg = known.length ? known.reduce((a, j) => a + j.total, 0) / known.length : 0;
  const waiting = js.filter(j => j.status === 'queued').length + running.filter(j => !j.total).length;
  const remaining = known.reduce((a, j) => a + j.total - j.done, 0) + waiting * avg;
  let text = `Overall: ${finished} of ${js.length} books finished (${Math.floor(p)}%)`;
  if(speed > 0) text += ` · ${fmtSpeed(speed)}`;
  const eta = avg ? etaText(remaining, speed) : '';
  if(eta) text += ` · ${eta}`;
  document.getElementById('overall-text').textContent = text;
}
async function dl(items){ await api('/api/download', {asins: items}); poll(); }
function dlAsin(asin){ const b = lib.find(x => x.asin === asin); dl([b ? {asin: b.asin, title: b.title} : asin]); }
async function convert(asin){
  const fmt = document.getElementById('fmt-'+asin).value;
  const b = lib.find(x => x.asin === asin);
  const r = await api('/api/convert', {asin, format: fmt, title: b ? b.title : ''});
  const d = await r.json();
  if(d.error) alert(d.error);
  poll();
}
function dlAll(){
  const todo = lib.filter(b => !b.downloaded);
  if(!todo.length){ alert('All books are already on disk.'); return; }
  if(confirm(`Download ${todo.length} book(s)? This can take a while and use a lot of disk space.`))
    dl(todo.map(b => ({asin: b.asin, title: b.title})));
}
async function saveDir(){
  const v = document.getElementById('outdir').value.trim();
  if(!v) return;
  const r = await fetch('/api/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({out_dir: v})});
  const d = await r.json();
  if(d.error){ alert(d.error); return; }
  document.getElementById('outdir').value = d.out_dir;
}
let polling = false, hadActive = false;
async function poll(){
  if(polling) return; polling = true;
  status = await (await fetch('/api/status')).json(); render(); renderOverall(); polling = false;
  const active = Object.values(status).some(j => ['queued','downloading','converting'].includes(j.status));
  if(active){ hadActive = true; setTimeout(poll, 1000); }
  else if(hadActive){ hadActive = false; load(false); }   // refresh "on disk" markers
}
async function quitApp(){
  if(!confirm('Quit the app? Downloads in progress will stop.')) return;
  await api('/api/quit'); document.body.innerHTML = '<h1>App closed. You can close this tab.</h1>';
}
load(false);
</script>"""


def free_port(preferred=5055):
    for port in (preferred, 0):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("no free port")


if __name__ == "__main__":
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    print(f"\n  Audible Library Backup is running at {url}\n"
          f"  Your browser should open automatically. Keep this window open while you use it.\n")
    threading.Thread(target=lambda: (time.sleep(1.2), webbrowser.open(url)), daemon=True).start()
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
