#!/usr/bin/env python3
"""Clipwright: a local web app to download videos, cut clips, crop them for shorts and add subtitles.

Run:  python3 server.py   (opens http://127.0.0.1:8765 in your browser)
Needs ffmpeg and yt-dlp; Whisper subtitles need faster-whisper. The installers set all of this up.
Works on macOS, Windows and Linux. Everything runs on this computer; nothing is uploaded anywhere.
"""
import json
import platform
import sys
import webbrowser
import mimetypes
import os
import re
import shutil
import socketserver
import subprocess
import threading
import time
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import captions

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DOWNLOADS = ROOT / "downloads"
CACHE = DOWNLOADS / ".cache"
APP = "Clipwright"
VERSION = "1.0.0"
OS = platform.system()  # "Darwin", "Windows" or "Linux"
EXE = ".exe" if OS == "Windows" else ""
HOST, PORT = "127.0.0.1", int(os.environ.get("PORT", "8765"))
# child Python tools (yt-dlp, Whisper) should talk UTF-8 to us on every OS (Windows defaults to cp1252)
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")


def find_ffmpeg():
    """ffmpeg with libass (needed to burn in subtitles). Homebrew's plain ffmpeg lacks it, so prefer ffmpeg-full."""
    env = os.environ.get("CLIPWRIGHT_FFMPEG")
    cands = [env] if env else []
    cands += [str(ROOT / "bin" / ("ffmpeg" + EXE)),
              "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", "/usr/local/opt/ffmpeg-full/bin/ffmpeg"]
    if OS == "Windows":  # winget puts a link here, which a fresh PATH may not include yet
        cands.append(os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return shutil.which("ffmpeg") or "ffmpeg"


FFMPEG = find_ffmpeg()
_probe = Path(FFMPEG).with_name("ffprobe" + EXE)
FFPROBE = str(_probe) if _probe.is_file() else (shutil.which("ffprobe") or "ffprobe")


def _venv_python():
    for c in (ROOT / ".venv" / "bin" / "python", ROOT / ".venv" / "Scripts" / "python.exe"):
        if c.is_file():
            return c
    return Path(sys.executable)


VENV_PY = _venv_python()


def _ytdlp_cmd():
    """yt-dlp from this Python (pip install keeps it current), else the one on PATH."""
    for py in (Path(sys.executable), VENV_PY):
        r = subprocess.run([str(py), "-c", "import yt_dlp"], capture_output=True)
        if r.returncode == 0:
            return [str(py), "-m", "yt_dlp"]
    return [shutil.which("yt-dlp") or "yt-dlp"]


def find_deno():
    """yt-dlp needs a JavaScript runtime (Deno) to read YouTube. The installers put one in place."""
    cands = [os.environ.get("CLIPWRIGHT_DENO"), shutil.which("deno"),
             str(Path.home() / ".deno" / "bin" / ("deno" + EXE)), "/opt/homebrew/bin/deno", "/usr/local/bin/deno"]
    if OS == "Windows":
        cands.append(os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\deno.exe"))
    return next((c for c in cands if c and os.path.isfile(c)), None)


YTDLP = _ytdlp_cmd()
# keep yt-dlp's own ffmpeg use (merging, cutting sections) on the same ffmpeg
YTDLP += ["--ffmpeg-location", FFMPEG] if os.path.isfile(FFMPEG) else []
DENO = find_deno()
YTDLP += ["--js-runtimes", f"deno:{DENO}"] if DENO else []
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")

DOWNLOADS.mkdir(exist_ok=True)
CACHE.mkdir(exist_ok=True)

# ---------------------------------------------------------------- save folder (remembered in settings.json)
SETTINGS_FILE = ROOT / "settings.json"
MEDIA_EXT = {".mp4", ".m4a", ".webm", ".mkv", ".mov", ".mp3", ".srt"}
try:
    SETTINGS = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
except (OSError, ValueError):
    SETTINGS = {}


def save_settings():
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(SETTINGS, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_FILE)


def usable_dir(p):
    return p.is_dir() and os.access(p, os.W_OK)


def out_dir():
    """Where finished files go: the folder the user chose, or ./downloads if it's gone (e.g. a drive unplugged)."""
    env = os.environ.get("CLIPWRIGHT_OUT")
    if env and not SETTINGS.get("out_dir"):
        try:
            Path(env).expanduser().mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    d = SETTINGS.get("out_dir") or env
    if d:
        p = Path(d).expanduser()
        if usable_dir(p):
            return p
    return DOWNLOADS


def settings_view():
    d = out_dir()
    home = str(Path.home())
    shown = str(d)
    if shown.startswith(home):
        shown = "~" + shown[len(home):]
    missing = bool(SETTINGS.get("out_dir")) and d == DOWNLOADS
    return {"out_dir": str(d), "display": shown, "is_default": d == DOWNLOADS, "missing": missing,
            "wanted": SETTINGS.get("out_dir")}


def find_output(name):
    """A finished file by name, in the save folder (or the default one, for files made before a switch)."""
    if not name or "/" in name or name.startswith("."):
        return None
    for d in (out_dir(), DOWNLOADS):
        root = d.resolve()
        p = (root / name).resolve()
        if p.parent == root and p.is_file():
            return p
    return None


def place(src, dst, move):
    """Put a finished file in the save folder. Links/renames only work on the same disk, so fall back to copying."""
    try:
        if move:
            src.rename(dst)
        else:
            os.link(src, dst)
    except OSError:
        if move:
            shutil.move(str(src), str(dst))
        else:
            shutil.copyfile(src, dst)


def choose_folder_dialog():
    """Open this computer's own folder picker. Returns a path, or None if cancelled."""
    cur = str(out_dir())
    prompt = f"Choose where {APP} saves your videos"
    if OS == "Darwin":
        c = cur.replace("\\", "\\\\").replace('"', '\\"')
        script = f'set d to choose folder with prompt "{prompt}" default location (POSIX file "{c}")\nPOSIX path of d'
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
        if r.returncode != 0:
            if "-128" in r.stderr:  # user pressed Cancel
                return None
            raise RuntimeError(r.stderr.strip() or "Couldn't open the folder picker")
        return r.stdout.strip()
    if OS == "Windows":
        ps = ("Add-Type -AssemblyName System.Windows.Forms;"
              "$f = New-Object System.Windows.Forms.FolderBrowserDialog;"
              f"$f.Description = '{prompt}'; $f.SelectedPath = $env:CW_CUR; $f.ShowNewFolderButton = $true;"
              "$o = New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
              "if ($f.ShowDialog($o) -eq 'OK') { $f.SelectedPath }")
        r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=900, env={**os.environ, "CW_CUR": cur})
        return r.stdout.strip() or None
    for cmd in (["zenity", "--file-selection", "--directory", f"--title={prompt}", f"--filename={cur}/"],
                ["kdialog", "--getexistingdirectory", cur, "--title", prompt]):
        if shutil.which(cmd[0]):
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
            return r.stdout.strip() or None
    raise RuntimeError("No folder picker found. Install zenity (sudo apt install zenity), "
                       "or set CLIPWRIGHT_OUT=/path/to/folder before starting.")


def reveal(p):
    """Show a file (or the save folder) in Finder / Explorer / the file manager."""
    if OS == "Darwin":
        subprocess.Popen(["open", "-R", str(p)] if p else ["open", str(out_dir())])
    elif OS == "Windows":
        subprocess.Popen(f'explorer /select,"{p}"' if p else f'explorer "{out_dir()}"')
    else:
        subprocess.Popen(["xdg-open", str(p.parent if p else out_dir())])

JOBS = {}
JOBS_LOCK = threading.Lock()

CROPS = {
    "original": None,
    "9:16": "crop='min(iw,ih*9/16)':'min(ih,iw*16/9)',scale=-2:'min(1920,ih)'",
    "1:1": "crop='min(iw,ih)':'min(iw,ih)'",
    "4:5": "crop='min(iw,ih*4/5)':'min(ih,iw*5/4)'",
    "16:9": "crop='min(iw,ih*16/9)':'min(ih,iw*9/16)'",
}
# Full HD vertical: scale every 9:16 crop to exactly 1080x1920 (sharp lanczos) so the
# platforms don't squeeze a 608x1080 upload harder than they need to.
HD_916 = "crop='min(iw,ih*9/16)':'min(ih,iw*16/9)',scale=1080:1920:flags=lanczos,setsar=1"
CROP_RATIO = {"9:16": 9 / 16, "1:1": 1.0, "4:5": 4 / 5, "16:9": 16 / 9}


# ---------------------------------------------------------------- helpers
def valid_url(url):
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.netloc)


def parse_time(value):
    """'90', '1:30', '01:01:30', '1:30.5' -> seconds (float). Empty -> None."""
    if value is None:
        return None
    value = str(value).strip()
    if not value:
        return None
    parts = value.split(":")
    if len(parts) > 3:
        raise ValueError(f"bad time: {value}")
    secs = 0.0
    for p in parts:
        secs = secs * 60 + float(p)
    if secs < 0:
        raise ValueError(f"bad time: {value}")
    return secs


def fmt_time(secs):
    secs = int(secs)
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}-{m:02d}-{s:02d}" if h else f"{m:02d}-{s:02d}"


def slug(text, maxlen=60):
    text = re.sub(r"[^\w\- ]+", "", text, flags=re.UNICODE).strip()
    text = re.sub(r"\s+", "_", text)
    return (text[:maxlen] or "video").strip("_")


def title_name(text, maxlen=90):
    """A readable file name (spaces kept) that YouTube can use as the video title on upload."""
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", text or "")
    text = re.sub(r"\s+", " ", text).strip().lstrip(".").strip()
    return text[:maxlen].strip()


def part_path(job, i, ext):
    """'<name> - Part N.ext' when the user named the clips, else None (detailed names)."""
    nm = (job.get("_req") or {}).get("naming")
    if not nm or not nm.get("title"):
        return None
    return unique_path(out_dir() / f"{nm['title']} - Part {nm['start'] + i - 1}{ext}")


def unique_path(path):
    if not path.exists():
        return path
    i = 2
    while True:
        cand = path.with_name(f"{path.stem}_{i}{path.suffix}")
        if not cand.exists():
            return cand
        i += 1


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- info
INFO_CACHE = {}


def get_info(url):
    hit = INFO_CACHE.get(url)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    result = _fetch_info(url)
    INFO_CACHE[url] = (time.time(), result)
    INFO_CACHE[result["webpage_url"]] = (time.time(), result)
    return result


def _fetch_info(url):
    out = subprocess.run(
        [*YTDLP, "-J", "--no-playlist", "--no-warnings", "--", url],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip().splitlines()[-1] if out.stderr.strip() else "yt-dlp failed")
    info = json.loads(out.stdout)
    duration = info.get("duration") or 0
    formats = info.get("formats") or []

    def size_of(f):
        s = f.get("filesize") or f.get("filesize_approx")
        if not s and f.get("tbr") and duration:
            s = f["tbr"] * 1000 / 8 * duration
        return s or 0

    audio = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best_audio = max(audio, key=lambda f: f.get("abr") or f.get("tbr") or 0, default=None)
    audio_size = size_of(best_audio) if best_audio else 0

    by_height = {}
    for f in formats:
        h = f.get("height")
        if not h or f.get("vcodec") in (None, "none"):
            continue
        cur = by_height.get(h)
        # prefer mp4/avc for compatibility, then bigger fps
        score = (1 if (f.get("vcodec") or "").startswith("avc") else 0, f.get("fps") or 0, size_of(f))
        if cur is None or score > cur[0]:
            by_height[h] = (score, f)

    options = []
    for h in sorted(by_height, reverse=True):
        f = by_height[h][1]
        has_audio = f.get("acodec") not in (None, "none")
        options.append({
            "id": f"v{h}",
            "label": f"{h}p" + (f" {int(f['fps'])}fps" if (f.get("fps") or 0) > 30 else ""),
            "height": h,
            "codec": (f.get("vcodec") or "").split(".")[0],
            "size": size_of(f) + (0 if has_audio else audio_size),
        })
    if best_audio:
        options.append({"id": "audio", "label": "Audio only (m4a)", "height": 0,
                        "codec": (best_audio.get("acodec") or "").split(".")[0], "size": audio_size})

    return {
        "captions": pick_caption_track(info),
        "id": info.get("id"),
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "duration": duration,
        "thumbnail": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url") or url,
        "options": options,
        "aspect": (info["width"] / info["height"]) if info.get("width") and info.get("height") else 16 / 9,
    }


def pick_caption_track(info):
    """Best YouTube caption track in the video's own language: uploaded captions first, then auto."""
    lang = (info.get("language") or "").split("-")[0] or None
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    auto = info.get("automatic_captions") or {}

    def has_json3(tracks):
        return any(t.get("ext") == "json3" for t in tracks or [])

    if lang:
        for k in sorted(manual, key=len):
            if k.split("-")[0] == lang and has_json3(manual[k]):
                return {"key": k, "kind": "manual", "lang": lang}
    elif len(manual) == 1:
        k = next(iter(manual))
        if has_json3(manual[k]):
            return {"key": k, "kind": "manual", "lang": k.split("-")[0]}
    orig = [k for k in auto if k.endswith("-orig")]
    if lang and f"{lang}-orig" in auto and has_json3(auto[f"{lang}-orig"]):
        return {"key": f"{lang}-orig", "kind": "auto", "lang": lang}
    if lang and lang in auto and has_json3(auto[lang]):
        return {"key": lang, "kind": "auto", "lang": lang}
    if len(orig) == 1 and has_json3(auto[orig[0]]):
        return {"key": orig[0], "kind": "auto", "lang": orig[0].split("-")[0]}
    return None


# ---------------------------------------------------------------- subtitles
def youtube_words(job, url, info):
    """Download the video's YouTube captions (json3) once and return them as word timings, or None."""
    cap = info.get("captions")
    if not cap:
        return None
    cache = CACHE / f"{info['id']}.yt.words.json"
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8-sig"))
    update(job, phase="Getting YouTube captions")
    out_tmpl = CACHE / f"{info['id']}.ytsub.%(ext)s"
    cmd = [*YTDLP, "--skip-download", "--no-playlist", "--no-warnings", "--sub-format", "json3",
           "--sub-langs", cap["key"], "--write-subs" if cap["kind"] == "manual" else "--write-auto-subs",
           "-o", str(out_tmpl), "--", url]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    f = CACHE / f"{info['id']}.ytsub.{cap['key']}.json3"
    if r.returncode != 0 or not f.is_file():
        return None
    words = captions.words_from_json3(f)
    if not words:
        return None
    cache.write_text(json.dumps(words), encoding="utf-8")
    return words


def whisper_words(job, media, cache, label=""):
    """Transcribe a media file with Whisper (word timings). Cached at `cache`."""
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8-sig"))["words"]
    if subprocess.run([str(VENV_PY), "-c", "import faster_whisper"], capture_output=True).returncode != 0:
        raise RuntimeError("Whisper isn't installed. Run the installer again, or: pip install faster-whisper")
    update(job, phase=f"Loading Whisper{label}")
    tmp = cache.with_suffix(".tmp")
    cmd = [str(VENV_PY), str(ROOT / "transcribe.py"), str(media), str(tmp), "--model", WHISPER_MODEL]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
                            env={**os.environ, "CLIPWRIGHT_FFMPEG": FFMPEG})
    job["_proc"] = proc
    err = None
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("PROG "):
            update(job, phase=f"Transcribing{label} · {num(line[5:]) * 100:.0f}%")
        elif line.startswith("ERROR "):
            err = line[6:]
    proc.wait()
    if job.get("cancelled"):
        raise RuntimeError("Cancelled")
    if proc.returncode != 0 or not tmp.is_file():
        raise RuntimeError("Whisper failed: " + (err or "unknown error"))
    tmp.rename(cache)
    return json.loads(cache.read_text(encoding="utf-8-sig"))["words"]


def probe_aspect(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "csv=p=0", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        w, h = (int(x) for x in r.stdout.strip().split(",")[:2])
        return w / h
    except ValueError:
        return 16 / 9


def write_subs(job, i, words, subs, aspect, dst):
    """Make the .ass file to burn in (returns its path or None) and the .srt next to dst if asked."""
    files = []
    ass = None
    if subs.get("style") in ("bold", "classic"):
        ass = CACHE / f"{job['id']}_{i}.ass"
        ass.write_text(captions.make_ass(words, subs["style"], aspect), encoding="utf-8")
    if subs.get("srt") or subs.get("style") == "none":
        srt = unique_path(dst.with_suffix(".srt"))
        srt.write_text(captions.make_srt(words), encoding="utf-8")
        files.append({"name": srt.name, "size": srt.stat().st_size})
    return ass, files


# ---------------------------------------------------------------- jobs
def new_job(**fields):
    jid = uuid.uuid4().hex[:10]
    job = {
        "id": jid, "status": "queued", "phase": "Queued", "error": None,
        "percent": 0.0, "downloaded": 0, "total": 0, "speed": 0, "eta": None,
        "started": time.time(), "download_started": None, "download_seconds": None,
        "avg_speed": None, "finished": None, "files": [], "log": [],
        "clip_index": 0, "clip_count": 0,
    }
    job.update(fields)
    with JOBS_LOCK:
        JOBS[jid] = job
    return job


def update(job, **fields):
    with JOBS_LOCK:
        job.update(fields)


# Every download job keeps a small state file, so a stopped, failed or interrupted job
# (app closed, computer asleep, network gone) can be resumed: finished clips are kept,
# downloaded parts are reused, and yt-dlp continues a half-done download.
JOB_DIR = CACHE / "jobs"
JOB_DIR.mkdir(exist_ok=True)


def save_job_state(job):
    if "_req" not in job:
        return
    state = {"id": job["id"], "title": job.get("title"), "url": job.get("url"), "req": job["_req"],
             "status": job["status"], "error": job.get("error"), "started": job["started"],
             "done": job["_done"], "parts": job["_parts"]}
    tmp = JOB_DIR / (job["id"] + ".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(JOB_DIR / (job["id"] + ".json"))


def drop_job_state(jid):
    (JOB_DIR / (jid + ".json")).unlink(missing_ok=True)
    for p in CACHE.glob(jid + "_*"):  # leftover clip parts of this job
        if p.is_file():
            p.unlink(missing_ok=True)


def done_files(job):
    """Files of the clips this job already finished, in clip order, if they still exist."""
    out = []
    for k in sorted(job["_done"], key=int):
        out.extend(job["_done"][k])
    return out


def clip_finished(job, i):
    files = job["_done"].get(str(i))
    if files and all(find_output(f["name"]) for f in files):
        return files
    job["_done"].pop(str(i), None)
    return None


def mark_clip_done(job, i, files):
    job["_done"][str(i)] = files
    save_job_state(job)


def load_saved_jobs():
    for f in JOB_DIR.glob("*.json"):
        try:
            st = json.loads(f.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if st.get("status") == "done":
            f.unlink(missing_ok=True)
            continue
        job = new_job(url=st.get("url"), title=st.get("title"))
        with JOBS_LOCK:
            JOBS.pop(job["id"], None)
            job["id"] = st["id"]
            JOBS[st["id"]] = job
        job.update(_req=st["req"], _done=st.get("done") or {}, _parts=st.get("parts") or {},
                   hd=bool(st["req"].get("hd")), started=st.get("started") or time.time())
        interrupted = st.get("status") in ("queued", "running")
        job.update(status="error", phase="Interrupted" if interrupted else "Stopped",
                   error=(f"{APP} was closed before this finished." if interrupted else st.get("error")),
                   finished=time.time(), files=done_files(job),
                   clip_count=len(st["req"].get("clips") or []) or 0)


PROG_RE = re.compile(r"^PROG\|(.*)\|(.*)\|(.*)\|(.*)\|(.*)$")


def download_source(job, url, video_id, opt):
    """Download (or reuse) the full source file for this quality. Returns its Path."""
    height = opt["height"]
    audio_only = opt["id"] == "audio"
    stem = f"{video_id}_{'audio' if audio_only else f'{height}p'}"
    for existing in (CACHE / (stem + e) for e in (".mp4", ".m4a")):
        if existing.is_file() and existing.stat().st_size > 0:
            size = existing.stat().st_size
            update(job, phase="Using cached download", percent=100, downloaded=size, total=size,
                   download_seconds=0, avg_speed=None, cached=True)
            return existing

    if audio_only:
        fmt = "ba[ext=m4a]/ba"
        extra = ["-x", "--audio-format", "m4a"]
    else:
        fmt = (f"bv*[height={height}][vcodec^=avc]+ba[ext=m4a]/"
               f"bv*[height={height}]+ba/b[height={height}]/"
               f"bv*[height<={height}]+ba/b")
        extra = ["--merge-output-format", "mp4"]

    cmd = [
        *YTDLP, "--no-playlist", "--newline", "--no-warnings", "--continue",
        "-N", "8",  # parallel fragment downloads: much faster when YouTube throttles a single connection
        "-f", fmt, *extra,
        "--progress-template",
        "download:PROG|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
        "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s",
        "-o", str(CACHE / (stem + ".%(ext)s")),
        "--", url,
    ]
    update(job, phase="Downloading", download_started=time.time())
    t0 = time.time()
    # yt-dlp may download video and audio as two streams; keep a running total across them
    done_before = 0
    last_dl = 0
    stream_totals = []
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1)
    job["_proc"] = proc
    for line in proc.stdout:
        line = line.rstrip()
        m = PROG_RE.match(line)
        if not m:
            if line:
                job["log"] = (job["log"] + [line])[-15:]
                if "[Merger]" in line or "[ExtractAudio]" in line:
                    update(job, phase="Merging video + audio")
            continue
        dl, tot, est, spd, eta = (num(x) for x in m.groups())
        dl = dl or 0
        total = tot or est or 0
        if dl < last_dl:  # a new stream started
            done_before += stream_totals[-1] if stream_totals else last_dl
        if not stream_totals or dl < last_dl:
            stream_totals.append(total)
        else:
            stream_totals[-1] = total or stream_totals[-1]
        last_dl = dl
        overall_dl = done_before + dl
        expected = max(opt.get("size") or 0, done_before + total)
        # yt-dlp's own ETA is per stream; compute one for the whole download
        eta = (expected - overall_dl) / spd if spd and expected > overall_dl else eta
        update(job, downloaded=overall_dl, total=expected, speed=spd or 0, eta=eta,
               percent=min(99.9, overall_dl / expected * 100) if expected else 0)
    proc.wait()
    if job.get("cancelled"):
        raise RuntimeError("Cancelled")
    if proc.returncode != 0:
        msg = next((l for l in reversed(job["log"]) if "ERROR" in l), "yt-dlp failed")
        raise RuntimeError(msg)

    files = [p for p in (CACHE / (stem + e) for e in (".mp4", ".m4a", ".mkv", ".webm")) if p.is_file()]
    if not files:
        raise RuntimeError("Download finished but no file found")
    src = max(files, key=lambda p: p.stat().st_size)
    secs = time.time() - t0
    size = src.stat().st_size
    update(job, percent=100, downloaded=size, total=size, speed=0, eta=0,
           download_seconds=secs, avg_speed=size / secs if secs > 0 else None)
    return src


def ffmpeg_cut(job, src, dst, start, end, crop, audio_only, duration, on_pct=None, sub_file=None):
    seg_len = (end if end is not None else duration) - (start or 0)
    hd = crop == "9:16" and job.get("hd")
    vf = ",".join(x for x in (HD_916 if hd else CROPS.get(crop),
                              f"subtitles=filename='{Path(sub_file).name}'" if sub_file else None) if x)
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if end is not None:
        cmd += ["-t", f"{seg_len:.3f}"]
    if audio_only:
        cmd += ["-vn", "-c:a", "aac", "-b:a", "192k"]
    else:
        if vf:
            cmd += ["-vf", vf]
        cmd += ["-c:v", "libx264", "-preset", "fast" if hd else "veryfast", "-crf", "18" if hd else "20",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
    # render to a hidden temp file first, so a stop or a closed app never leaves a broken clip
    tmp = dst.with_name("." + dst.stem + ".rendering" + dst.suffix)
    cmd.append(str(tmp))

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
                            cwd=str(Path(sub_file).parent) if sub_file else None)
    job["_proc"] = proc
    for line in proc.stdout:
        if line.startswith("out_time_us=") and seg_len > 0:
            us = num(line.split("=", 1)[1])
            if us:
                clip_pct = min(100.0, us / 1e6 / seg_len * 100)
                if on_pct:
                    on_pct(clip_pct / 100)
                else:
                    n, i = job["clip_count"], job["clip_index"]
                    update(job, percent=((i - 1) + clip_pct / 100) / n * 100)
    err = proc.stderr.read()
    proc.wait()
    if job.get("cancelled") or proc.returncode != 0:
        tmp.unlink(missing_ok=True)
    if job.get("cancelled"):
        raise RuntimeError("Cancelled")
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg: " + (err.strip().splitlines()[-1] if err.strip() else "failed"))
    tmp.replace(dst)


FF_STATS_RE = re.compile(r"size=\s*(\d+)\s*([KMG]i?B).*?time=(\d+):(\d+):([\d.]+)")
UNITS = {"KiB": 1024, "KB": 1000, "MiB": 1024 ** 2, "MB": 1000 ** 2, "GiB": 1024 ** 3, "GB": 1000 ** 3}


def download_section(job, url, opt, start, end, out_stem, on_progress):
    """Download only [start, end) of the video with yt-dlp (cut exactly at those times).
    on_progress(fraction, bytes) is called as ffmpeg reports progress. Returns the file Path."""
    audio_only = opt["id"] == "audio"
    height = opt["height"]
    if audio_only:
        fmt, extra = "ba[ext=m4a]/ba", ["-x", "--audio-format", "m4a"]
    else:
        fmt = (f"bv*[height={height}][vcodec^=avc]+ba[ext=m4a]/"
               f"bv*[height={height}]+ba/b[height={height}]/"
               f"bv*[height<={height}]+ba/b")
        extra = ["--merge-output-format", "mp4", "--force-keyframes-at-cuts"]
    section = f"*{start:.3f}-{'inf' if end is None else f'{end:.3f}'}"
    seg_len = max(0.1, (end if end is not None else job["_duration"]) - start)
    cmd = [*YTDLP, "--no-playlist", "--newline", "--no-warnings", "-f", fmt, *extra,
           "--download-sections", section, "-o", str(out_stem) + ".%(ext)s", "--", url]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1)
    job["_proc"] = proc
    for line in proc.stdout:  # ffmpeg progress uses \r; universal newlines splits on it
        m = FF_STATS_RE.search(line)
        if m:
            size = int(m.group(1)) * UNITS.get(m.group(2), 1024)
            t = int(m.group(3)) * 3600 + int(m.group(4)) * 60 + float(m.group(5))
            on_progress(min(1.0, t / seg_len), size)
        elif line.strip():
            job["log"] = (job["log"] + [line.strip()])[-15:]
    proc.wait()
    if job.get("cancelled"):
        raise RuntimeError("Cancelled")
    if proc.returncode != 0:
        msg = next((l for l in reversed(job["log"]) if "ERROR" in l), "yt-dlp failed")
        raise RuntimeError(msg)
    for ext in (".mp4", ".m4a", ".mkv", ".webm"):
        p = Path(str(out_stem) + ext)
        if p.is_file():
            return p
    raise RuntimeError("Section download finished but no file found")


def run_sections(job, url, info, opt, clips, crop, subs):
    """Clip-only mode: fetch just each clip's part of the video, then crop / add subtitles if asked."""
    audio_only = opt["id"] == "audio"
    n = len(clips)
    burn = bool(subs) and subs.get("style") in ("bold", "classic") and not audio_only
    needs_encode = (crop != "original" and not audio_only) or burn
    dl_share = 0.75 if needs_encode else 1.0  # share of the progress bar used by downloading
    duration = info["duration"]
    lens = [((c["end"] if c["end"] is not None else duration) - c["start"]) for c in clips]
    total_len = sum(lens) or 1
    expected = (opt.get("size") or 0) * total_len / duration if duration else 0
    job["_duration"] = duration
    update(job, clip_count=n, total=int(expected), phase="Downloading", download_started=time.time())

    t0 = time.time()
    done_len, done_bytes = 0.0, 0
    samples = []  # (time, bytes) for a smoothed speed
    parts = []
    for i, (c, L) in enumerate(zip(clips, lens), 1):
        if clip_finished(job, i):
            parts.append(None)
            done_len += L
            continue
        saved = job["_parts"].get(str(i))
        if saved and (CACHE / saved).is_file():
            part = CACHE / saved
            parts.append(part)
            done_len += L
            done_bytes += part.stat().st_size
            update(job, downloaded=done_bytes)
            continue
        for old in CACHE.glob(f"{job['id']}_{i}.*"):  # half-written part from a stopped run
            if old.suffix != ".json":
                old.unlink(missing_ok=True)
        update(job, clip_index=i, phase=f"Downloading clip {i} of {n}" if n > 1 else "Downloading")

        def on_progress(frac, size, _L=L, _done_len=done_len, _done_bytes=done_bytes):
            now = time.time()
            got = _done_bytes + size
            samples.append((now, got))
            while len(samples) > 2 and now - samples[0][0] > 3:
                samples.pop(0)
            dt = samples[-1][0] - samples[0][0]
            speed = (samples[-1][1] - samples[0][1]) / dt if dt > 0.3 else 0
            overall = (_done_len + frac * _L) / total_len
            est_total = max(expected, got / overall if overall > 0.05 else expected)
            eta = (est_total - got) / speed if speed > 0 else None
            update(job, downloaded=got, total=int(est_total), speed=speed, eta=eta,
                   percent=min(99.0, overall * dl_share * 100))

        stem = CACHE / f"{job['id']}_{i}"
        part = download_section(job, url, opt, c["start"], c["end"], stem, on_progress)
        parts.append(part)
        job["_parts"][str(i)] = part.name
        save_job_state(job)
        done_len += L
        done_bytes += part.stat().st_size
        update(job, downloaded=done_bytes)

    secs = time.time() - t0
    update(job, downloaded=done_bytes, total=done_bytes, speed=0, eta=0,
           download_seconds=secs, avg_speed=done_bytes / secs if secs > 0 else None,
           percent=dl_share * 100)

    # subtitles: YouTube captions cover every clip; otherwise transcribe each downloaded part
    yt = None
    if subs and subs["source"] in ("auto", "youtube"):
        yt = youtube_words(job, url, info)
        if yt is None and subs["source"] == "youtube":
            raise RuntimeError("This video has no YouTube captions. Choose Whisper instead.")

    base = slug(info["title"] or info["id"])
    q = "audio" if audio_only else f"{opt['height']}p"
    out = []
    for i, (c, part) in enumerate(zip(clips, parts), 1):
        prev = clip_finished(job, i)
        if prev:
            out.extend(prev)
            update(job, files=list(out))
            continue
        s, e = c["start"], c["end"]
        tag = f"_{fmt_time(s)}_to_{fmt_time(e if e is not None else duration)}"
        ctag = "_" + crop.replace(":", "x") if crop != "original" and not audio_only else ""
        stag = "_subs" if burn else ""
        ext_i = '.mp4' if needs_encode else part.suffix
        dst = part_path(job, i, ext_i) or unique_path(out_dir() / f"{base}_{q}{tag}{ctag}{stag}{ext_i}")
        extra, ass = [], None
        if subs:
            if yt is not None:
                words = captions.slice_words(yt, s, e)
            else:
                label = f" clip {i} of {n}" if n > 1 else ""
                words = whisper_words(job, part, CACHE / f"{job['id']}_{i}.whisper.json", label)
            aspect = CROP_RATIO.get(crop) or (probe_aspect(part) if not audio_only else 1)
            ass, extra = write_subs(job, i, words, subs, aspect, dst)
            if audio_only:
                ass = None
        if needs_encode:
            update(job, clip_index=i, phase=(f"Rendering clip {i} of {n}" if n > 1 else "Rendering"))
            ffmpeg_cut(job, part, dst, None, None, crop, False, (e if e is not None else duration) - s,
                       on_pct=lambda f, _i=i: update(job, percent=(dl_share + (1 - dl_share) * ((_i - 1) + f) / n) * 100),
                       sub_file=ass)
            part.unlink(missing_ok=True)
        else:
            place(part, dst, move=True)
        made = [{"name": dst.name, "size": dst.stat().st_size}] + list(extra)
        job["_parts"].pop(str(i), None)
        mark_clip_done(job, i, made)
        out.extend(made)
        update(job, files=list(out))


def run_job(job, url, option_id, clips, crop, mode="full", subs=None):
    try:
        update(job, status="running", phase="Reading video info")
        save_job_state(job)
        info = get_info(url)
        opt = next((o for o in info["options"] if o["id"] == option_id), None)
        if not opt:
            raise RuntimeError("That quality is not available")
        audio_only = opt["id"] == "audio"
        if clips and mode == "sections":
            run_sections(job, url, info, opt, clips, crop, subs)
            update(job, status="done", phase="Done", percent=100, finished=time.time())
            drop_job_state(job["id"])
            return
        src = download_source(job, url, info["id"], opt)
        update(job, finished_download=time.time())

        base = slug(info["title"] or info["id"])
        q = "audio" if audio_only else f"{opt['height']}p"
        ext = ".m4a" if audio_only else ".mp4"
        burn = bool(subs) and subs.get("style") in ("bold", "classic") and not audio_only
        needs_processing = bool(clips) or (crop != "original" and not audio_only) or burn

        words_all = None
        if subs:
            if subs["source"] in ("auto", "youtube"):
                words_all = youtube_words(job, url, info)
                if words_all is None and subs["source"] == "youtube":
                    raise RuntimeError("This video has no YouTube captions. Choose Whisper instead.")
            if words_all is None:  # one transcript for the whole video, reused by every clip
                words_all = whisper_words(job, src, CACHE / f"{info['id']}.whisper.json", "")
        aspect = CROP_RATIO.get(crop) or (probe_aspect(src) if not audio_only else 1)

        if not needs_processing:
            dst = unique_path(out_dir() / f"{base}_{q}{src.suffix}")
            place(src, dst, move=False)
            files = [{"name": dst.name, "size": dst.stat().st_size}]
            if subs:
                files += write_subs(job, 1, words_all, subs, aspect, dst)[1]
            update(job, files=files)
        else:
            ranges = clips or [{"start": None, "end": None}]
            n = len(ranges)
            update(job, clip_count=n, percent=0)
            out = []
            for i, c in enumerate(ranges, 1):
                prev = clip_finished(job, i) if clips else None
                if prev:
                    out.extend(prev)
                    update(job, files=list(out))
                    continue
                s, e = c["start"], c["end"]
                update(job, clip_index=i,
                       phase=f"Rendering clip {i} of {n}" if clips else "Rendering video")
                tag = f"_{fmt_time(s or 0)}_to_{fmt_time(e if e is not None else info['duration'])}" if clips else ""
                ctag = "" if crop == "original" or audio_only else "_" + crop.replace(":", "x")
                stag = "_subs" if burn else ""
                dst = (part_path(job, i, ext) if clips else None) or \
                    unique_path(out_dir() / f"{base}_{q}{tag}{ctag}{stag}{ext}")
                ass, extra = None, []
                if subs:
                    ass, extra = write_subs(job, i, captions.slice_words(words_all, s, e), subs, aspect, dst)
                    if not burn:
                        ass = None
                ffmpeg_cut(job, src, dst, s, e, crop, audio_only, info["duration"], sub_file=ass)
                made = [{"name": dst.name, "size": dst.stat().st_size}] + list(extra)
                if clips:
                    mark_clip_done(job, i, made)
                out.extend(made)
                update(job, files=list(out))
        update(job, status="done", phase="Done", percent=100, finished=time.time())
        drop_job_state(job["id"])
    except Exception as exc:  # noqa: BLE001
        stopped = bool(job.get("cancelled"))
        update(job, status="error", phase="Stopped" if stopped else "Failed",
               error=None if stopped else str(exc), finished=time.time())
        save_job_state(job)
    finally:
        job.pop("_proc", None)


def run_transcript_job(job, url):
    """Get the whole video's transcript (YouTube captions, else Whisper on the audio) as sentences."""
    try:
        update(job, status="running", phase="Reading video info")
        info = get_info(url)
        words = youtube_words(job, url, info)
        source = "youtube"
        if words is None:
            source = "whisper"
            cache = CACHE / f"{info['id']}.whisper.json"
            if not cache.is_file():
                audio = next((o for o in info["options"] if o["id"] == "audio"), None)
                if not audio:
                    raise RuntimeError("This video has no audio track to transcribe")
                src = download_source(job, url, info["id"], audio)
                words = whisper_words(job, src, cache, "")
            else:
                words = whisper_words(job, None, cache, "")
        update(job, result={"source": source, "sentences": captions.sentences(words),
                                   # compact word list for the live subtitle preview
                                   "words": [[round(w["s"], 2), round(w["e"], 2), w["w"]] for w in words]},
               status="done", phase="Done", percent=100, finished=time.time())
    except Exception as exc:  # noqa: BLE001
        update(job, status="error", phase="Failed", error=str(exc), finished=time.time())
    finally:
        job.pop("_proc", None)


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP}/{VERSION}"

    def log_message(self, fmt, *args):
        pass

    def _local_only(self):
        """Only this app's own page may use the API. Blocks other websites (cross-site requests to
        localhost) and DNS rebinding (a foreign host name pointing at 127.0.0.1)."""
        ok_hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}"}
        if (self.headers.get("Host") or "") not in ok_hosts:
            self._json({"error": "Forbidden host"}, 403)
            return False
        origin = self.headers.get("Origin")
        if origin and origin.replace("http://", "", 1) not in ok_hosts:
            self._json({"error": "Forbidden origin"}, 403)
            return False
        return True

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def _send_zip(self, q):
        """Stream several files from downloads/ as one .zip (stored, no recompression: video is already compressed)."""
        paths, seen = [], set()
        for name in q.get("n", []):
            p = find_output(name)
            if p and p.name not in seen:
                seen.add(p.name)
                paths.append(p)
        if not paths:
            return self._json({"error": "No files to save"}, 404)
        base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", (q.get("as") or [APP])[0]).strip()[:120] or APP
        fname = base + ".zip"
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        # ascii fallback + utf-8 name for titles with non-ascii characters
        ascii_name = fname.encode("ascii", "ignore").decode() or "clipwright.zip"
        self.send_header("Content-Disposition", f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(fname)}")
        self.send_header("Connection", "close")  # no Content-Length: the body ends when the connection closes
        self.end_headers()
        try:
            with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for p in paths:
                    zf.write(p, arcname=p.name)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser cancelled the save
        self.close_connection = True

    def _send_file(self, path, download=False):
        if not path.is_file():
            return self._json({"error": "not found"}, 404)
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        size = path.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a) if a else max(0, size - int(b))
            end = int(b) if a and b else size - 1
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(1 << 20, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)

    def do_GET(self):
        if not self._local_only():
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send_file(STATIC / "index.html")
        if path.startswith("/static/"):
            p = (STATIC / unquote(path[8:])).resolve()
            if STATIC in p.parents:
                return self._send_file(p)
            return self._json({"error": "not found"}, 404)
        if path == "/api/files":
            files = sorted((p for p in out_dir().iterdir()
                            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in MEDIA_EXT),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            return self._json([{"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime}
                               for p in files])
        if path == "/api/jobs":  # unfinished jobs that can be resumed (they survive a restart)
            return self._json([{"id": j["id"], "title": j.get("title") or ""} for j in list(JOBS.values())
                               if "_req" in j and j["status"] == "error"])
        if path.startswith("/api/jobs/"):
            job = JOBS.get(path.rsplit("/", 1)[-1])
            if not job:
                return self._json({"error": "no such job"}, 404)
            now = time.time()
            data = {k: v for k, v in job.items() if not k.startswith("_") and k != "info"}
            data["resumable"] = "_req" in job and job["status"] == "error"
            data["elapsed"] = (job["finished"] or now) - job["started"]
            if job["download_started"] and job["download_seconds"] is None:
                data["download_elapsed"] = now - job["download_started"]
            else:
                data["download_elapsed"] = job["download_seconds"]
            return self._json(data)
        if path == "/api/settings":
            return self._json(settings_view())
        if path == "/zip":
            return self._send_zip(parse_qs(urlparse(self.path).query))
        if path.startswith("/files/") or path.startswith("/view/"):
            name = unquote(path.split("/", 2)[2])
            p = find_output(name)
            if not p:
                return self._json({"error": "not found"}, 404)
            return self._send_file(p, download=path.startswith("/files/"))
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._local_only():
            return
        # a JSON content type can't be sent cross-site without a CORS preflight, which we never allow
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._json({"error": "Expected JSON"}, 415)
        path = urlparse(self.path).path
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError) as exc:
            return self._json({"error": str(exc)}, 400)

        if path == "/api/settings":
            d = body.get("out_dir")
            if d:
                p = Path(str(d)).expanduser()
                if not p.is_absolute():
                    return self._json({"error": "Use a full folder path"}, 400)
                if not usable_dir(p):
                    return self._json({"error": "That folder doesn't exist or can't be written to"}, 400)
                SETTINGS["out_dir"] = str(p.resolve())
            else:
                SETTINGS.pop("out_dir", None)  # back to the default folder
            save_settings()
            return self._json(settings_view())

        if path == "/api/settings/choose":
            try:
                chosen = choose_folder_dialog()
            except Exception as exc:  # noqa: BLE001
                return self._json({"error": str(exc)}, 500)
            if not chosen:
                return self._json({**settings_view(), "cancelled": True})
            p = Path(chosen)
            if not usable_dir(p):
                return self._json({"error": f"{APP} can't write to that folder"}, 400)
            SETTINGS["out_dir"] = str(p.resolve())
            save_settings()
            return self._json(settings_view())

        if path == "/api/reveal":
            p = find_output(body.get("name") or "")
            reveal(p)
            return self._json({"ok": True})

        if path == "/api/info":
            url = (body.get("url") or "").strip()
            if not valid_url(url):
                return self._json({"error": "Enter a valid http(s) link"}, 400)
            try:
                return self._json(get_info(url))
            except Exception as exc:  # noqa: BLE001
                return self._json({"error": str(exc)}, 400)

        if path == "/api/download":
            url = (body.get("url") or "").strip()
            if not valid_url(url):
                return self._json({"error": "Enter a valid http(s) link"}, 400)
            crop = body.get("crop") or "original"
            if crop not in CROPS:
                return self._json({"error": "Unknown crop"}, 400)
            info = body.get("info") if isinstance(body.get("info"), dict) else None
            duration = (info or {}).get("duration") or 0
            clips = []
            try:
                for c in body.get("clips") or []:
                    s, e = parse_time(c.get("start")), parse_time(c.get("end"))
                    if s is None and e is None:
                        continue
                    s = s or 0.0
                    if duration and s >= duration:
                        raise ValueError(f"Clip start {c.get('start')} is past the end of the video")
                    if e is not None and e <= s:
                        raise ValueError(f"Clip end must be after start ({c.get('start')} → {c.get('end')})")
                    clips.append({"start": s, "end": e})
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            job = new_job(url=url, title=(info or {}).get("title"))
            job["hd"] = crop == "9:16" and bool(body.get("hd"))
            job.update(_done={}, _parts={},
                       _req={"url": url, "option_id": body.get("option") or "", "clips": clips,
                             "crop": crop, "mode": "sections" if body.get("mode") == "sections" else "full",
                             "subs": None, "hd": job["hd"]})
            mode = "sections" if body.get("mode") == "sections" else "full"
            subs = None
            sb = body.get("subs")
            if isinstance(sb, dict) and sb.get("on"):
                subs = {"source": sb.get("source") if sb.get("source") in ("auto", "youtube", "whisper") else "auto",
                        "style": sb.get("style") if sb.get("style") in ("bold", "classic", "none") else "bold",
                        "srt": bool(sb.get("srt"))}
            job["_req"]["subs"] = subs
            nm = body.get("naming")
            if clips and isinstance(nm, dict) and title_name(nm.get("title")):
                try:
                    start = max(1, min(99999, int(nm.get("start") or 1)))
                except (TypeError, ValueError):
                    start = 1
                job["_req"]["naming"] = {"title": title_name(nm.get("title")), "start": start}
            save_job_state(job)
            threading.Thread(target=run_job, args=(job, url, body.get("option") or "", clips, crop, mode, subs),
                             daemon=True).start()
            return self._json({"job": job["id"]})

        if path == "/api/transcript":
            url = (body.get("url") or "").strip()
            if not valid_url(url):
                return self._json({"error": "Enter a valid http(s) link"}, 400)
            job = new_job(url=url, kind="transcript")
            threading.Thread(target=run_transcript_job, args=(job, url), daemon=True).start()
            return self._json({"job": job["id"]})

        if path.startswith("/api/jobs/") and path.endswith("/resume"):
            job = JOBS.get(path.split("/")[3])
            if not job or "_req" not in job:
                return self._json({"error": "This job can't be resumed"}, 404)
            if job["status"] in ("queued", "running"):
                return self._json({"error": "Already running"}, 409)
            r = job["_req"]
            update(job, status="queued", phase="Resuming", error=None, cancelled=False, percent=0,
                   speed=0, eta=None, finished=None, started=time.time(), download_started=None,
                   download_seconds=None, avg_speed=None, cached=False, files=done_files(job), log=[])
            threading.Thread(target=run_job, args=(job, r["url"], r["option_id"], r["clips"], r["crop"],
                                                   r["mode"], r["subs"]), daemon=True).start()
            return self._json({"ok": True})

        if path.startswith("/api/jobs/") and path.endswith("/dismiss"):
            jid = path.split("/")[3]
            job = JOBS.get(jid)
            if job and job["status"] in ("queued", "running"):
                return self._json({"error": "Stop it first"}, 409)
            with JOBS_LOCK:
                JOBS.pop(jid, None)
            if re.fullmatch(r"[0-9a-f]{10}", jid):
                drop_job_state(jid)
            return self._json({"ok": True})

        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job = JOBS.get(path.split("/")[3])
            if not job:
                return self._json({"error": "no such job"}, 404)
            job["cancelled"] = True
            proc = job.get("_proc")
            if proc and proc.poll() is None:
                proc.terminate()
            return self._json({"ok": True})

        return self._json({"error": "not found"}, 404)


load_saved_jobs()

class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # skip HTTPServer's reverse-DNS lookup of 127.0.0.1 (socket.getfqdn), which can hang for
        # a long time on some networks and would stop the app from starting
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def main():
    url = f"http://{HOST}:{PORT}"
    open_browser = "--no-browser" not in sys.argv and not os.environ.get("CLIPWRIGHT_NO_BROWSER")
    try:
        srv = Server((HOST, PORT), Handler)
    except OSError:  # port taken: most likely Clipwright is already running
        print(f"{APP} is already running at {url}")
        if open_browser:
            webbrowser.open(url)
        return
    print(f"{APP} {VERSION} is running at {url}")
    print(f"Videos save to {out_dir()}")
    print("Keep this window open while you use it. Press Ctrl+C (or close it) to stop.")
    if open_browser:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
