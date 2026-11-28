#!/usr/bin/env python3
"""
Asset Manager — a local, read-only media asset index for video editors.

Scans folders of video / image / audio files, describes visual assets with a
local Ollama vision model (middle frame only), indexes searchable keywords,
and serves a small local web page for searching.

Everything is standard-library Python + ffmpeg/ffprobe + Ollama. Your media
files are never modified.

Commands:
  python3 asset_manager.py add <folder>    register a folder to index
  python3 asset_manager.py remove <folder> unregister it (and its files)
  python3 asset_manager.py roots           list registered folders
  python3 asset_manager.py scan            incremental update (new/changed only)
  python3 asset_manager.py reindex         full rebuild (re-runs model on all)
  python3 asset_manager.py serve           start the search web page (default)
"""

import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

# ---------------------------------------------------------------- config ---

SCRIPT_DIR = Path(__file__).resolve().parent
DB_PATH = SCRIPT_DIR / "asset_index.db"
HTML_PATH = SCRIPT_DIR / "index.html"

OLLAMA_URL = "http://127.0.0.1:11434"
MODEL = "qwen2.5vl:3b"          # your local vision model
FRAME_SIZE = 512                # max dimension of the frame sent to the model
                                # (512 is stable + fast; larger frames can
                                # overflow the vision compute buffers)
PORTS = [8765, 8766, 8767, 8768, 8769]

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".mpg", ".mpeg",
              ".mts", ".m2ts", ".wmv", ".flv", ".3gp"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".tiff",
              ".tif", ".bmp", ".gif"}
AUDIO_EXTS = {".mp3", ".wav", ".aiff", ".aif", ".flac", ".m4a", ".ogg",
              ".opus", ".wma", ".aac"}

# Words that carry no search value in asset filenames.
JUNK_WORDS = {
    "final", "copy", "export", "render", "output", "new", "old", "untitled",
    "screenshot", "img", "image", "images", "video", "videos", "clip", "clips",
    "footage", "movie", "film",
    "mp4", "mov", "mkv", "webm", "m4v", "avi", "mpg", "mpeg", "mts", "m2ts",
    "wmv", "flv", "jpg", "jpeg", "png", "webp", "heic", "heif", "tif", "tiff",
    "bmp", "gif", "mp3", "wav", "aiff", "aif", "flac", "m4a", "ogg", "opus",
    "wma", "aac",
    "hd", "uhd", "sd", "prores", "h264", "h265", "hevc", "av1", "log", "raw",
    "lut", "proxy", "proxies", "cache", "cached",
    "edit", "edited", "project", "proj", "sequence", "seq", "timeline",
    "comp", "composition", "layer", "title", "slide", "draft", "wip", "test",
    "backup", "bak", "temp", "tmp", "master", "mix", "mixdown", "bounce",
    "version", "ver", "vers", "cropped", "crop",
    "the", "and", "for", "with", "of", "to", "in", "on", "my", "me", "an",
    "as", "at", "by", "or", "is", "it",
}
JUNK_RES = [re.compile(p) for p in (
    r"^v\d+$", r"^\d+$", r"^\d+(p|k|fps)$", r"^\d+x\d+$", r"^\d{4}$",
)]

PROMPT = """You are tagging one frame of a media file for a video editor's searchable asset library.
Reply in EXACTLY this format, nothing else:
DESCRIPTION: one short line (max 15 words) saying what is shown
KEYWORDS: 8-15 lowercase comma-separated search words: main subject, setting or place, shot type (close-up, wide shot, aerial, timelapse, slow motion, static shot), lighting or time of day, colors, mood
Use simple common words an editor would type to find this asset."""

SEP_RE = re.compile(r"[\s_\-.()\[\]{}+,&]+")
NONWORD_RE = re.compile(r"[^a-z0-9]")
BASENUM_RE = re.compile(r"^([a-z]{3,})\d+$")

HAS_FTS = False
SCAN_LOCK = threading.Lock()
STATE = {"running": False, "done": 0, "total": 0, "current": "",
         "errors": [], "last": None, "cancel": False,
         "scan_folder": "", "scan_types": []}

# Backup configuration
BACKUP_DIR = SCRIPT_DIR / "backups"
MAX_BACKUPS = 20  # Keep last 20 backups (about 10 refreshes worth)

# Auto-backup triggers - these are called automatically before index changes
def auto_backup(trigger):
    """Create an automatic backup with trigger type (refresh, reindex, update)."""
    return create_backup(trigger)


def create_backup(reason="manual"):
    """Create a timestamped backup of the index database."""
    if not DB_PATH.exists():
        return None
    BACKUP_DIR.mkdir(exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    backup_name = f"asset_index_{timestamp}_{reason}.db"
    backup_path = BACKUP_DIR / backup_name
    try:
        # Force SQLite to flush WAL to main database before backup
        conn = connect()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        
        # Create a temporary copy first to ensure atomic snapshot
        temp_path = backup_path.with_suffix('.db.tmp')
        shutil.copy(DB_PATH, temp_path)
        # Touch to ensure current timestamp
        temp_path.touch()
        # Atomically move to final destination
        temp_path.rename(backup_path)
        # Clean up old backups (keep only MAX_BACKUPS most recent)
        backups = sorted(BACKUP_DIR.glob("asset_index_*.db"), reverse=True)
        for old in backups[MAX_BACKUPS:]:
            old.unlink()
        return str(backup_path)
    except Exception as e:
        print(f"  !! Backup failed: {e}", file=sys.stderr)
        return None


def list_backups():
    """List available backups."""
    if not BACKUP_DIR.exists():
        return []
    backups = []
    for f in sorted(BACKUP_DIR.glob("asset_index_*.db"), reverse=True):
        stat = f.stat()
        backups.append({
            "path": str(f),
            "name": f.name,
            "size": stat.st_size,
            "created": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
            "files": _count_backup_files(f)
        })
    return backups


def _count_backup_files(backup_path):
    """Count files in a backup database."""
    try:
        conn = sqlite3.connect(str(backup_path))
        count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        conn.close()
        return count
    except:
        return 0


def restore_backup(backup_path):
    """Restore index from a backup file."""
    if not Path(backup_path).exists():
        return {"restored": False, "error": "backup file not found"}
    # FIX: don't restore while a scan is writing to the database
    if STATE.get("running"):
        return {"restored": False, "error": "cannot restore while scan is running"}
    try:
        # Create a backup of current state before overwriting
        create_backup("pre_restore")
        # Force checkpoint before restoring to reconcile any pending WAL
        conn = connect()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        shutil.copy2(backup_path, DB_PATH)
        return {"restored": True, "path": backup_path,
                "files": _count_backup_files(backup_path)}
    except Exception as e:
        return {"restored": False, "error": str(e)}

# ---------------------------------------------------------------- sqlite ---


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def ensure_schema(conn):
    global HAS_FTS
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS files (
        id INTEGER PRIMARY KEY,
        path TEXT UNIQUE,
        name TEXT, ext TEXT, type TEXT,
        size INTEGER, mtime REAL,
        duration REAL, width INTEGER, height INTEGER,
        description TEXT, model_keywords TEXT, name_keywords TEXT,
        keywords TEXT, indexed_at TEXT
    );
    CREATE TABLE IF NOT EXISTS roots (path TEXT PRIMARY KEY,
                                      enabled INTEGER NOT NULL DEFAULT 1);
    """)
    try:   # older databases created before the enabled column existed
        conn.execute("ALTER TABLE roots ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
    except sqlite3.OperationalError:
        pass
    try:   # type filter per root (comma-separated: "video,image,audio")
        conn.execute("ALTER TABLE roots ADD COLUMN types TEXT")
    except sqlite3.OperationalError:
        pass
    HAS_FTS = True
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5("
            "name, description, keywords, content='files', content_rowid='id')")
    except sqlite3.OperationalError:
        HAS_FTS = False
    if HAS_FTS:
        conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON files BEGIN
            INSERT INTO files_fts(rowid, name, description, keywords)
            VALUES (new.id, new.name, new.description, new.keywords);
        END;
        CREATE TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON files BEGIN
            INSERT INTO files_fts(files_fts, rowid, name, description, keywords)
            VALUES ('delete', old.id, old.name, old.description, old.keywords);
        END;
        CREATE TRIGGER IF NOT EXISTS files_au AFTER UPDATE ON files BEGIN
            INSERT INTO files_fts(files_fts, rowid, name, description, keywords)
            VALUES ('delete', old.id, old.name, old.description, old.keywords);
            INSERT INTO files_fts(rowid, name, description, keywords)
            VALUES (new.id, new.name, new.description, new.keywords);
        END;
        """)
    conn.commit()


# --------------------------------------------------------------- helpers ---


def classify(name):
    ext = os.path.splitext(name)[1].lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    return None


def dedupe(items):
    seen, out = set(), []
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


def name_tokens(path):
    """Cleaned, searchable words from the filename only."""
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    out = []
    for tok in SEP_RE.split(stem):
        tok = NONWORD_RE.sub("", tok)
        if not tok or len(tok) < 2 or tok in JUNK_WORDS:
            continue
        if any(r.match(tok) for r in JUNK_RES):
            continue
        out.append(tok)
        m = BASENUM_RE.match(tok)          # "city2" -> also index "city"
        if m and m.group(1) not in JUNK_WORDS:
            out.append(m.group(1))
    return dedupe(out)[:40]


def parse_model_text(text):
    desc, kws = "", []
    for raw in (text or "").splitlines():
        line = raw.strip()
        low = line.lower()
        if low.startswith("description:"):
            desc = line.split(":", 1)[1].strip()
        elif low.startswith("keywords:"):
            kws = [k.strip().lower() for k in line.split(":", 1)[1].split(",")
                   if k.strip()]
    if not desc:
        desc = re.sub(r"\s+", " ", (text or "").strip())[:300]
    kws = [re.sub(r"[^a-z0-9 -]", "", k).strip() for k in kws]
    kws = [k for k in kws if k and k not in ("keywords", "description")]
    kws = dedupe(kws)[:20]          # small models can loop; keep firsts only
    return desc, kws


def _ollama_up(timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(OLLAMA_URL + "/api/tags",
                                        timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def _bounce_ollama():
    """The vision runner occasionally stalls forever; restart Ollama."""
    print("  .. Ollama appears stuck — restarting it", file=sys.stderr,
          flush=True)
    subprocess.run(["osascript", "-e", 'tell application "Ollama" to quit'],
                   capture_output=True)
    time.sleep(3)
    subprocess.run(["open", "-a", "Ollama"], capture_output=True)
    _ollama_up()


def ollama_describe(jpg_path):
    with open(jpg_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    payload = json.dumps({
        "model": MODEL,
        "prompt": PROMPT,
        "images": [b64],
        "stream": False,
        "keep_alive": "1h",
        "options": {"temperature": 0.1, "num_ctx": 8192, "num_predict": 140},
    }).encode()
    req = urllib.request.Request(OLLAMA_URL + "/api/generate", data=payload,
                                 headers={"Content-Type": "application/json"})
    last_err = None
    fails = 0
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=75) as r:
                data = json.loads(r.read().decode())
            return parse_model_text(data.get("response", ""))
        except (urllib.error.URLError, urllib.error.HTTPError,
                ConnectionError, TimeoutError, OSError) as e:
            last_err = e
            fails += 1
            if fails >= 2:
                _bounce_ollama()
                fails = 0
            time.sleep(2)
    raise RuntimeError(f"ollama call failed after retries: {last_err}")


def probe_video(path):
    """(duration, width, height) or Nones — free metadata from ffprobe."""
    try:
        cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=width,height:format=duration",
               "-of", "json", path]
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=120).stdout or "{}"
        j = json.loads(out)
        dur = j.get("format", {}).get("duration")
        dur = float(dur) if dur else None
        st = (j.get("streams") or [{}])[0]
        return dur, st.get("width"), st.get("height")
    except Exception:
        return None, None, None


def make_jpeg(path, kind, tmpdir):
    """Return (jpeg_path or None, duration, width, height)."""
    out = os.path.join(tmpdir, "frame.jpg")
    if kind == "video":
        dur, w, h = probe_video(path)
        ss = f"{max((dur or 0) / 2.0, 0.0):.3f}"
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-ss", ss, "-i", path, "-frames:v", "1",
               "-vf", f"scale={FRAME_SIZE}:{FRAME_SIZE}:force_original_aspect_ratio=decrease",
               "-q:v", "4", out]
        subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return (out if os.path.exists(out) else None), dur, w, h
    # image — sips is macOS built-in, handles HEIC, never upscales
    subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions",
                    "85", "-Z", str(FRAME_SIZE), path, "--out", out],
                   capture_output=True, text=True, timeout=60)
    if not os.path.exists(out):   # e.g. webp on older macOS
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-i", path, "-frames:v", "1",
               "-vf", f"scale={FRAME_SIZE}:{FRAME_SIZE}:force_original_aspect_ratio=decrease",
               "-q:v", "4", out]
        subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    return (out if os.path.exists(out) else None), None, None, None


def index_one(conn, path, log=None):
    """Index a single file. Returns True on success."""
    try:
        kind = classify(path)
        if not kind:
            return False
        st = os.stat(path)
        tokens = name_tokens(path)
        desc, mkw, dur, w, h = "", [], None, None, None
        
        # FIX: preserve user-edited keywords before overwriting
        existing = conn.execute("SELECT keywords, model_keywords FROM files WHERE path=?", (path,)).fetchone()
        preserved_user_kw = []
        if existing:
            old_kw = set((existing["keywords"] or "").split(", "))
            old_model = set((existing["model_keywords"] or "").split(", "))
            # Keywords not in model_keywords are user edits - preserve them
            preserved_user_kw = [k for k in (existing["keywords"] or "").split(", ") 
                                 if k and k not in old_model]
        
        if kind in ("video", "image"):
            with tempfile.TemporaryDirectory() as td:
                frame, dur, w, h = make_jpeg(path, kind, td)
                if frame:
                    try:
                        desc, mkw = ollama_describe(frame)
                    except Exception as e:
                        _record_error(path, f"model: {e}")
                else:
                    _record_error(path, "could not extract frame/resize image")
        kw = dedupe(tokens + mkw + preserved_user_kw)  # FIX: include preserved user edits
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("""
            INSERT INTO files (path, name, ext, type, size, mtime, duration,
                               width, height, description, model_keywords,
                               name_keywords, keywords, indexed_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET
                name=excluded.name, ext=excluded.ext, type=excluded.type,
                size=excluded.size, mtime=excluded.mtime,
                duration=excluded.duration, width=excluded.width,
                height=excluded.height, description=excluded.description,
                model_keywords=excluded.model_keywords,
                name_keywords=excluded.name_keywords,
                keywords=excluded.keywords, indexed_at=excluded.indexed_at
        """, (path, os.path.basename(path), os.path.splitext(path)[1].lower(),
              kind, st.st_size, st.st_mtime, dur, w, h, desc,
              ", ".join(mkw), ", ".join(tokens), ", ".join(kw), now))
        conn.commit()
        if log:
            head = desc[:90] or "(no description)"
            log(f"      {head}")
            log(f"      kw: {', '.join(kw[:10])}")
        return True
    except Exception as e:
        _record_error(path, str(e)[:200])
        return False


def rename_update(conn, old_path, new_path):
    """File moved/renamed: update path + name keywords, keep the model's work."""
    row = conn.execute(
        "SELECT description, model_keywords FROM files WHERE path=?",
        (old_path,)).fetchone()
    if not row:
        return
    tokens = name_tokens(new_path)
    mkw = [k.strip() for k in (row["model_keywords"] or "").split(",") if k.strip()]
    conn.execute("""
        UPDATE files SET path=?, name=?, ext=?, type=?, name_keywords=?,
                         keywords=?, indexed_at=? WHERE path=?
    """, (new_path, os.path.basename(new_path),
          os.path.splitext(new_path)[1].lower(), classify(new_path) or "video",
          ", ".join(tokens), ", ".join(dedupe(tokens + mkw)),
          time.strftime("%Y-%m-%d %H:%M:%S"), old_path))
    conn.commit()


def _record_error(path, msg):
    STATE["errors"].append({"path": path, "error": msg})
    if len(STATE["errors"]) > 50:
        del STATE["errors"][:-50]
    print(f"  !! {os.path.basename(path)}: {msg}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------ scan ---


def run_scan(full=False, progress=None, log=None, root_override=None, type_filter=None,
             folder_override=None):
    """Incremental scan: index new/changed files, detect renames (single files
    and whole renamed folders), protect hidden / temporarily missing roots
    from cleanup, and drop genuinely deleted files.
    root_override: if set, only scan that specific root (used when adding a new folder).
    type_filter: if set, only scan files of these types (e.g., ["video", "image"])
    folder_override: if set, only scan files under this one folder — lets the user
    re-index a single subfolder of an already indexed root without touching the rest."""
    with SCAN_LOCK:
        if STATE["running"]:
            return False
        STATE["running"] = True
        STATE["cancel"] = False
        STATE["errors"] = []
        STATE["done"] = STATE["total"] = 0
        STATE["current"] = ""
        # Set scan context info
        if folder_override:
            parts = folder_override.rstrip("/").split("/")
            # last two components give context without a huge path
            STATE["scan_folder"] = "/".join(parts[-2:]) if len(parts) > 1 else parts[0]
        elif root_override:
            STATE["scan_folder"] = os.path.basename(root_override)
        else:
            STATE["scan_folder"] = "All folders"
        STATE["scan_types"] = type_filter if type_filter else ["video", "image", "audio"]

    stats = {"added": 0, "updated": 0, "renamed": 0, "removed": 0, "failed": 0}
    t0 = time.time()

    def report(done, total, current):
        STATE.update(done=done, total=total, current=current)
        if progress:
            progress(done, total, current)

    try:
        conn = connect()
        ensure_schema(conn)
        if full:
            conn.execute("DELETE FROM files")
            conn.commit()
        roots = conn.execute("SELECT path, types FROM roots WHERE enabled = 1").fetchall()
        if root_override:
            roots = [r for r in roots if r["path"] == root_override]

        missing_roots = []   # enabled but not on disk (unmounted or renamed)
        current = {}
        if folder_override:
            # Targeted scan of one folder (a subfolder of an indexed root):
            # only that subtree is walked, and the types the user just picked
            # win over the root's stored type preference — otherwise a root
            # saved as "audio" would silently ignore an explicit video scan.
            walk_targets = [(folder_override, None)] if os.path.isdir(folder_override) else []
            if not walk_targets:
                _record_error(folder_override, "folder not found")
        else:
            walk_targets = []
            for root_row in roots:
                root = root_row["path"]
                root_types = (root_row["types"] or "").split(",") if root_row["types"] else None
                root_types = [t.strip() for t in root_types if t.strip()] if root_types else None
                if not os.path.isdir(root):
                    print(f"  !! folder not found (unmounted or renamed?): {root}",
                          file=sys.stderr)
                    missing_roots.append(root)
                    continue
                walk_targets.append((root, root_types))

        for root, root_types in walk_targets:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in filenames:
                    if fn.startswith(".") or fn.startswith("._"):
                        continue
                    ftype = classify(fn)
                    if not ftype:
                        continue
                    # Filter by scan-level type filter (from Refresh)
                    if type_filter and ftype not in type_filter:
                        continue
                    # Filter by root's type preferences
                    if root_types and ftype not in root_types:
                        continue
                    p = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    current[p] = (st.st_size, st.st_mtime)

        report(0, len(current), "")

        # When type_filter is active, only compare against files of those types
        # This prevents removing other types when scanning with a filter
        if folder_override:
            # Targeted scan: compare only against rows inside the chosen folder,
            # so nothing elsewhere in the index can look stale and get purged.
            frag = "(path = ? OR path LIKE ? ESCAPE '\\')"
            fparams = [folder_override, _like_escape(folder_override) + "/%"]
            if type_filter:
                frag += " AND type IN (" + ",".join("?" * len(type_filter)) + ")"
                fparams += list(type_filter)
            db = {r["path"]: (r["size"], r["mtime"])
                  for r in conn.execute(
                      f"SELECT path, size, mtime FROM files WHERE {frag}", fparams)}
        elif root_override:
            # CRITICAL FIX: only compare against rows under THIS root,
            # so we don't purge files from *other* roots that we aren't walking
            frag_root = "(path = ? OR path LIKE ? ESCAPE '\\')"
            rparams = [root_override, _like_escape(root_override) + "/%"]
            if type_filter:
                frag_root += " AND type IN (" + ",".join("?" * len(type_filter)) + ")"
                rparams += list(type_filter)
            db = {r["path"]: (r["size"], r["mtime"])
                  for r in conn.execute(
                      f"SELECT path, size, mtime FROM files WHERE {frag_root}", rparams)}
        elif type_filter:
            type_placeholders = ",".join("?" * len(type_filter))
            db = {r["path"]: (r["size"], r["mtime"])
                  for r in conn.execute(
                      f"SELECT path, size, mtime FROM files WHERE type IN ({type_placeholders})",
                      type_filter)}
        else:
            db = {r["path"]: (r["size"], r["mtime"])
                  for r in conn.execute("SELECT path, size, mtime FROM files")}
        
        new = [p for p in current if p not in db]
        hidden = [r["path"] for r in
                  conn.execute("SELECT path FROM roots WHERE enabled = 0")]

        def _protected(p):
            # hidden roots keep their index by design; a root whose directory
            # is missing right now (unmounted / just renamed) must never have
            # its files purged by a scan that cannot see them
            return (any(p == h or p.startswith(h + "/") for h in hidden) or
                    any(p == m or p.startswith(m + "/") for m in missing_roots))

        stale = [p for p in db if p not in current]
        gone = [p for p in stale if not _protected(p)]
        changed = [p for p in current if p in db and
                   (db[p][0] != current[p][0] or
                    abs(db[p][1] - current[p][1]) > 1e-6)]

        # renames/moves: a row whose file is really gone from disk is matched
        # to any new file with the same size+mtime — across the whole index,
        # so a renamed parent folder (visible or hidden) relocates its entire
        # index with zero model calls, whichever order re-add/scan happen in.
        by_sig = {}
        for p in stale:
            if not os.path.exists(p):        # still-present rows (e.g. under
                by_sig.setdefault(           # hidden roots) are not stale
                    db[p], []).append(p)
        moved = []
        for p in sorted(new):
            cands = by_sig.get(current[p])
            if cands:
                moved.append((cands.pop(0), p))
        for gp, p in moved:
            rename_update(conn, gp, p)
            stats["renamed"] += 1
            if progress:
                progress(0, 0, f"renamed {os.path.basename(gp)}")
        moved_old = {gp for gp, _ in moved}
        moved_new = {p for _, p in moved}
        new = [p for p in new if p not in moved_new]

        # a stale row whose content provably still lives on disk at another
        # indexed path is a redundant duplicate — e.g. the folder was copied
        # into a registered root before the original went away, so a scan
        # re-created the rows at the new paths first. Drop the old rows; the
        # surviving rows keep all the model work.
        on_disk = {}
        for p, sig in current.items():
            on_disk.setdefault(sig, []).append(p)
        dup = {gp for gp in stale
               if gp not in moved_old and not os.path.exists(gp)
               and on_disk.get(db[gp])}
        for gp in sorted(dup | {p for p in gone if p not in moved_old}):
            conn.execute("DELETE FROM files WHERE path=?", (gp,))
            stats["removed"] += 1
        conn.commit()

        # retire root rows that are dead for good: directory missing from
        # disk AND no index rows left beneath them (e.g. a renamed folder
        # whose files were all just relocated). Never during a full rebuild,
        # and never during a targeted subfolder scan — that scan only sees
        # one folder, so it is in no position to judge a whole root dead.
        if not full and not folder_override:
            for rp in [r["path"] for r in conn.execute("SELECT path FROM roots")]:
                if os.path.isdir(rp):
                    continue
                n = conn.execute(
                    "SELECT COUNT(*) FROM files WHERE path = ? OR path LIKE ? ESCAPE '\\'",
                    (rp, _like_escape(rp) + "/%")).fetchone()[0]
                if not n:
                    conn.execute("DELETE FROM roots WHERE path=?", (rp,))
                    print(f"  – retired dead root: {rp}", file=sys.stderr)
            conn.commit()

        todo = sorted(new) + sorted(changed)
        newset = set(new)
        for i, p in enumerate(todo, 1):
            if STATE["cancel"]:
                stats["failed"] += 1
                break
            report(i, len(todo), os.path.basename(p))
            if index_one(conn, p, log=log):
                stats["added" if p in newset else "updated"] += 1
            else:
                stats["failed"] += 1

        conn.commit()
        
        # Auto-backup after successful scan (if any files were indexed)
        if (stats["added"] + stats["updated"] + stats["renamed"] > 0) and not STATE["cancel"]:
            create_backup("auto")
        
        STATE["last"] = {**stats, "seconds": round(time.time() - t0, 1), 
                         "canceled": STATE["cancel"]}
        return True
    except Exception as e:
        _record_error("(scan)", str(e)[:200])
        return False
    finally:
        STATE["running"] = False
        STATE["scan_folder"] = ""
        STATE["scan_types"] = []


def cli_progress(i, total, name):
    if total and i:
        print(f"[{i}/{total}] {name}", flush=True)


def cli_log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- search ---


def _like_escape(s):
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def hidden_roots(conn):
    return [r["path"] for r in
            conn.execute("SELECT path FROM roots WHERE enabled = 0")]


def root_where(roots, col="path"):
    """SQL fragment excluding files under the given hidden roots."""
    frags, params = [], []
    for r in roots:
        frags.append(f"{col} NOT LIKE ? ESCAPE '\\'")
        params.append(_like_escape(r) + "/%")
    return (" AND " + " AND ".join(frags) if frags else ""), params


def under_where(under, col="path"):
    """SQL fragment limiting results to a folder subtree (the tree-sidebar filter)."""
    if not under:
        return "", []
    return f" AND {col} LIKE ? ESCAPE '\\'", [_like_escape(under) + "/%"]


def search(q, types=None, limit=80, under=None):
    """Search index. types is a list like ['video','image'] or None for all."""
    conn = connect()
    terms = [t for t in re.findall(r"[a-z0-9]+", (q or "").lower())
             if len(t) >= 2][:10]
    frag_p, dparams_p = root_where(hidden_roots(conn))
    frag_f, dparams_f = root_where(hidden_roots(conn), "f.path")
    ufrag_p, uparams_p = under_where(under)
    ufrag_f, uparams_f = under_where(under, "f.path")
    
    # Build type filter: types=['video','image'] -> "AND type IN (?,?,?)"
    type_frag, type_params = "", []
    if types is not None and len(types) == 0:
        # Empty type list = no matches (user unchecked all types in UI)
        type_frag = " AND 1=0"  # Always false = no results
    elif types and len(types) > 0 and set(types) != {"video", "image", "audio"}:
        type_frag = " AND type IN (" + ",".join("?" * len(types)) + ")"
        type_params = list(types)
    
    if HAS_FTS:
        if not terms:
            tsql = "SELECT * FROM files WHERE 1=1" + frag_p + ufrag_p + type_frag
            targs = [*dparams_p, *uparams_p, *type_params]
            rows = conn.execute(tsql + " ORDER BY rowid DESC LIMIT ?",
                                (*targs, limit))
        else:
            ftsq = " OR ".join(t + "*" for t in terms)
            rows = conn.execute("""
                SELECT f.*, bm25(files_fts, 10.0, 3.0, 6.0) AS score
                FROM files f JOIN files_fts ON files_fts.rowid = f.id
                WHERE files_fts MATCH ?""" + frag_f + ufrag_f + type_frag + """
                ORDER BY score LIMIT ?""",
                (ftsq, *dparams_f, *uparams_f, *type_params, limit))
    else:
        if not terms:
            tsql = "SELECT * FROM files WHERE 1=1" + frag_p + ufrag_p + type_frag
            targs = [*dparams_p, *uparams_p, *type_params]
            rows = conn.execute(tsql + " ORDER BY rowid DESC LIMIT ?",
                                (*targs, limit))
        else:
            conds = ["(name || ' ' || description || ' ' || keywords LIKE ?)"
                     for _ in terms]
            sql = ("SELECT * FROM files WHERE " + " OR ".join(conds) + frag_p +
                   ufrag_p + type_frag + " LIMIT ?")
            args = [f"%{t}%" for t in terms] + dparams_p + uparams_p + type_params
            args.append(limit * 5)
            rows = conn.execute(sql, args)

    results = []
    for r in rows:
        d = dict(r)
        d["missing"] = not os.path.exists(d["path"])
        results.append(d)
    if not HAS_FTS and terms:
        results.sort(key=lambda d: -sum(t in (d["name"] + " " +
                     (d["description"] or "") + " " + (d["keywords"] or "")).lower()
                     for t in terms))
        results = results[:limit]
    return results


def counts(conn):
    frag, dparams = root_where(hidden_roots(conn))
    return {r["type"]: r["c"] for r in conn.execute(
        "SELECT type, COUNT(*) AS c FROM files WHERE 1=1" + frag +
        " GROUP BY type", dparams)}


def folder_tree():
    """Nested folder structure per registered root.
    Shows ALL folders on disk, even if they have 0 indexed files.
    Every node: {path, name, count, children}; roots also carry enabled."""
    conn = connect()
    ensure_schema(conn)
    out = []
    
    for r in conn.execute("SELECT path, enabled FROM roots ORDER BY path"):
        p = r["path"].rstrip("/")
        if not os.path.isdir(p):
            # Root folder doesn't exist on disk
            out.append({
                "path": p, 
                "name": p.split("/")[-1] or p,
                "enabled": bool(r["enabled"]),
                "missing": True,
                "count": 0,
                "files": 0, 
                "children": []
            })
            continue
        
        root_node = {"path": p, "name": p.split("/")[-1] or p,
                     "enabled": bool(r["enabled"]),
                     "missing": False,
                     "files": 0, "children": []}
        nodes = {p: root_node}
        
        # Load indexed file paths first; counts are attributed AFTER the
        # filesystem walk. Each file is counted EXACTLY ONCE, at its
        # immediate parent folder. (The old loop counted a file once per
        # ancestor level, inflating deep folders — e.g. sounds showed
        # 2667 instead of the real 1036.)
        indexed_paths = []
        for fr in conn.execute(
                "SELECT path FROM files WHERE path = ? OR path LIKE ? ESCAPE '\\'",
                (p, _like_escape(p) + "/%")):
            if fr["path"] != p:
                indexed_paths.append(fr["path"])
        
        # Walk the filesystem to get ALL folders (even empty ones)
        try:
            for dirpath, dirnames, filenames in os.walk(p):
                # Skip hidden directories
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                
                if dirpath == p:
                    continue  # Skip the root itself
                
                # Get relative path from root
                rel_path = dirpath[len(p) + 1:]
                if not rel_path:
                    continue
                
                # Build the path and ensure all parent nodes exist
                cur = p
                for part in rel_path.split("/"):
                    cur = cur + "/" + part
                    if cur not in nodes:
                        parent = cur.rsplit("/", 1)[0]
                        nodes[cur] = {
                            "path": cur, 
                            "name": part,
                            "files": 0,  # Will be set from folder_counts below
                            "children": []
                        }
                        nodes[parent]["children"].append(nodes[cur])
        except OSError:
            pass  # If we can't read a directory, continue with what we have
        
        # Set file counts: one count per file, at its immediate parent
        # folder (falling back to the nearest existing ancestor so totals
        # always match the index, even for files whose folder is missing
        # or hidden on disk).
        folder_counts = {}
        for fp in indexed_paths:
            parent = fp.rsplit("/", 1)[0]
            while parent not in nodes and len(parent) > len(p):
                parent = parent.rsplit("/", 1)[0]
            if parent not in nodes:
                parent = p
            folder_counts[parent] = folder_counts.get(parent, 0) + 1
        for folder_path, count in folder_counts.items():
            nodes[folder_path]["files"] = count
        
        def totals(n):
            t = n["files"]
            for c in n["children"]:
                t += totals(c)
            n["count"] = t
            n["children"].sort(key=lambda c: c["name"].lower())
            return t
        
        totals(root_node)
        out.append(root_node)
    
    return out


def status_payload():
    conn = connect()
    roots = [r["path"] for r in conn.execute(
        "SELECT path FROM roots WHERE enabled = 1 ORDER BY path")]
    folders = []
    for r in conn.execute("SELECT path, enabled FROM roots ORDER BY path"):
        p = r["path"]
        cnt = conn.execute(
            "SELECT COUNT(*) FROM files WHERE path = ? OR path LIKE ? ESCAPE '\\'",
            (p, _like_escape(p) + "/%")).fetchone()[0]
        folders.append({"path": p, "enabled": bool(r["enabled"]), "files": cnt})
    frag, dparams = root_where(hidden_roots(conn))
    n = conn.execute("SELECT COUNT(*) FROM files WHERE 1=1" + frag,
                     dparams).fetchone()[0]
    return {
        "running": STATE["running"], "done": STATE["done"],
        "total": STATE["total"], "current": STATE["current"],
        "errors": STATE["errors"][-5:], "error_count": len(STATE["errors"]),
        "last": STATE["last"], "counts": counts(conn),
        "total_files": n, "roots": roots, "folders": folders,
        "has_fts": HAS_FTS, "cancel": STATE["cancel"],
        "scan_folder": STATE.get("scan_folder", ""),
        "scan_types": STATE.get("scan_types", []),
    }


# ------------------------------------------------------ folder management ---


def register_root(path, types=None):
    """Register a folder to index. types is a list like ['video','image'] or None for all.
    Nested folders are merged, never duplicated:
    a new parent adopts its registered children (index rows kept — zero
    re-scan), and a folder already inside a registered parent is recognized
    as covered instead of being added again."""
    if not path:
        return {"added": False, "error": "no path given"}
    root = os.path.abspath(os.path.expanduser(path)).rstrip("/") or "/"
    if not os.path.isdir(root):
        return {"added": False, "error": f"not a folder: {root}"}
    conn = connect()
    ensure_schema(conn)
    
    types_str = ",".join(types) if types else None

    row = conn.execute("SELECT enabled, types FROM roots WHERE path=?", (root,)).fetchone()
    if row is not None:
        if not row["enabled"]:
            conn.execute("UPDATE roots SET enabled = 1, types = ? WHERE path=?", (types_str, root))
            conn.commit()
            threading.Thread(target=run_scan, kwargs={"root_override": root}, daemon=True).start()
            return {"added": True, "path": root, "scanning": True, "reactivated": True}
        # Already enabled - update types if different
        if types_str != row["types"]:
            old_types = set((row["types"] or "").split(",")) if row["types"] else None
            new_types = set(types) if types else None
            
            # If types changed, remove files that no longer match
            if new_types and (not old_types or new_types != old_types):
                for ftype in ["video", "image", "audio"]:
                    if ftype not in new_types:
                        # FIX: use escaped LIKE to prevent _ and % wildcard issues
                        conn.execute("DELETE FROM files WHERE path LIKE ? ESCAPE '\\' AND type=?", 
                                    (_like_escape(root) + "/%", ftype))
            
            conn.execute("UPDATE roots SET types = ? WHERE path=?", (types_str, root))
            conn.commit()
            # Scan for new files (incremental, not full)
            threading.Thread(target=run_scan, kwargs={"root_override": root}, daemon=True).start()
            return {"added": True, "path": root, "scanning": True, "types_updated": True}
        return {"added": False, "path": root, "error": "already registered"}

    # inside a registered folder? -> already covered by it (roots never nest)
    best = None
    for r in conn.execute("SELECT path, enabled FROM roots"):
        if root.startswith(r["path"].rstrip("/") + "/"):
            if best is None or len(r["path"]) > len(best["path"]):
                best = dict(r)
    if best is not None:
        if best["enabled"]:
            return {"added": False, "path": root, "covered_by": best["path"],
                    "message": ("Already indexed as part of “" +
                                (best["path"].rstrip("/").split("/")[-1] or best["path"]) +
                                "” — nothing to do, no scan needed")}
        conn.execute("UPDATE roots SET enabled = 1 WHERE path=?", (best["path"],))
        conn.commit()
        threading.Thread(target=run_scan, daemon=True).start()
        return {"added": True, "path": best["path"], "scanning": True,
                "reactivated": True,
                "message": ("Unhidden “" +
                            (best["path"].rstrip("/").split("/")[-1] or best["path"]) +
                            "”, which contains this folder — its index was kept")}

    # adopt registered subfolders: drop their root entries, keep all index rows
    adopted = [r["path"] for r in conn.execute("SELECT path FROM roots")
               if r["path"].startswith(root + "/")]
    for p in adopted:
        conn.execute("DELETE FROM roots WHERE path=?", (p,))
    conn.execute("INSERT INTO roots (path, enabled, types) VALUES (?, 1, ?)", (root, types_str))
    conn.commit()
    threading.Thread(target=run_scan, kwargs={"root_override": root}, daemon=True).start()
    return {"added": True, "path": root, "scanning": True, "adopted": adopted}


def set_root_enabled(path, enabled):
    """Checkbox handler: show (enabled=True) or hide (False) a folder's results.
    The index is always kept; unhiding also rescans for changes."""
    if not path:
        return {"ok": False, "error": "no path given"}
    root = os.path.abspath(os.path.expanduser(path)).rstrip("/")
    conn = connect()
    ensure_schema(conn)
    if not conn.execute("SELECT 1 FROM roots WHERE path=?", (root,)).fetchone():
        return {"ok": False, "error": "not registered"}
    conn.execute("UPDATE roots SET enabled = ? WHERE path=?",
                 (1 if enabled else 0, root))
    conn.commit()
    if enabled:
        threading.Thread(target=run_scan, daemon=True).start()
        return {"ok": True, "path": root, "enabled": True, "scanning": True}
    return {"ok": True, "path": root, "enabled": False}


def remove_folder(path):
    """Remove a folder's index entries (for subfolders and ad-hoc paths)."""
    if not path:
        return {"removed": False, "error": "no path given"}
    folder = os.path.abspath(os.path.expanduser(path)).rstrip("/")
    conn = connect()
    ensure_schema(conn)
    # FIX: use escaped LIKE to prevent _ and % from matching unintended paths
    cur = conn.execute("DELETE FROM files WHERE path=? OR path LIKE ? ESCAPE '\\'",
                       (folder, _like_escape(folder) + "/%"))
    conn.commit()
    if cur.rowcount:
        return {"removed": True, "count": cur.rowcount}
    return {"removed": False, "error": "no files found"}


def remove_file(path):
    """Remove a single file from the index."""
    if not path:
        return {"removed": False, "error": "no path given"}
    conn = connect()
    ensure_schema(conn)
    cur = conn.execute("DELETE FROM files WHERE path=?", (path,))
    conn.commit()
    if cur.rowcount:
        return {"removed": True, "count": 1}
    return {"removed": False, "error": "not found"}


def remove_root(path, purge=False):
    """Default: hide the folder (index kept, instant re-add). purge=True deletes."""
    if not path:
        return {"removed": False, "error": "no path given"}
    root = os.path.abspath(os.path.expanduser(path)).rstrip("/")
    conn = connect()
    ensure_schema(conn)
    if not conn.execute("SELECT 1 FROM roots WHERE path=?", (root,)).fetchone():
        return {"removed": False, "error": "not registered"}
    if purge:
        # FIX: use escaped LIKE to prevent _ and % from matching unintended paths
        cur = conn.execute("DELETE FROM files WHERE path=? OR path LIKE ? ESCAPE '\\'",
                           (root, _like_escape(root) + "/%"))
        conn.execute("DELETE FROM roots WHERE path=?", (root,))
        conn.commit()
        return {"removed": True, "purged": True, "count": cur.rowcount}
    conn.execute("UPDATE roots SET enabled = 0 WHERE path=?", (root,))
    conn.commit()
    return {"removed": True, "purged": False}


def pick_folder_and_register():
    """Show a native macOS folder picker, return the path for type confirmation."""
    try:
        r = subprocess.run(
            ["osascript", "-e",
             'POSIX path of (choose folder with prompt '
             '"Choose a folder of assets to index")'],
            capture_output=True, text=True)
    except Exception as e:
        return {"added": False, "error": str(e)}
    err = r.stderr or ""
    if "User canceled" in err or "(-128)" in err:
        return {"added": False, "canceled": True}
    if r.returncode != 0:
        return {"added": False, "error": err.strip() or "folder dialog failed"}
    path = (r.stdout or "").strip()
    if not path:
        return {"added": False, "error": "no folder selected"}
    # Return the path for the UI to confirm types
    return {"folder_selected": path}


# ----------------------------------------------------------------- server ---


class Handler(BaseHTTPRequestHandler):
    server_version = "AssetManager/1.0"

    def log_message(self, *a):
        pass

    def _send(self, body, code=200, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path == "/":
            try:
                self._send(HTML_PATH.read_bytes(), ctype="text/html; charset=utf-8")
            except OSError:
                self._send({"error": "index.html not found"}, 500)
        elif u.path == "/api/search":
            q = qs.get("q", [""])[0]
            type_params = qs.get("type", [])
            # Support both ?type=video,image and ?type=video&type=image
            types = []
            for tp in type_params:
                types.extend([t.strip() for t in tp.split(",") if t.strip()])
            types = [t for t in types if t.strip()]  # Keep all non-empty types including "none"
            # Special handling for "none" type (from UI when all checkboxes unchecked)
            if "none" in types:
                types = []  # Empty list = no matching results
            else:
                # Filter to only valid types
                types = [t for t in types if t in ("video", "image", "audio")]
                if not types:
                    types = None  # No type param = all types
            try:
                limit = min(int(qs.get("limit", ["80"])[0] or 80), 1000)
            except ValueError:
                limit = 80
            under = qs.get("under", [""])[0] or None
            self._send({"results": search(q, types, limit, under)})
        elif u.path == "/api/status":
            self._send(status_payload())
        elif u.path == "/api/tree":
            self._send({"roots": folder_tree()})
        elif u.path == "/api/duplicates":
            conn = connect()
            # FIX: exclude hidden roots from duplicates list
            hidden = hidden_roots(conn)
            frag, params = root_where(hidden)
            rows = conn.execute("""
                SELECT f.* FROM files f
                WHERE ({}) AND EXISTS (
                    SELECT 1 FROM files f2 
                    WHERE f2.id != f.id 
                    AND f2.size = f.size 
                    AND f2.name = f.name
                )
                ORDER BY f.name, f.size, f.path
            """.format("1=1" + frag), params).fetchall()
            results = [dict(r) for r in rows]
            for r in results:
                r["missing"] = not os.path.exists(r["path"])
            self._send({"results": results, "count": len(results)})
        elif u.path == "/api/backups":
            self._send({"backups": list_backups()})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(length).decode() or "{}")
        except Exception:
            body = {}
        if self.path == "/api/update":
            if STATE.get("running"):
                # If already running, check if we're canceling
                if body.get("cancel"):
                    STATE["cancel"] = True
                    self._send({"canceling": True})
                else:
                    self._send({"error": "already running"}, 400)
            else:
                # Type filter for refresh
                types = body.get("types") if body else None
                threading.Thread(target=run_scan, kwargs={"type_filter": types}, daemon=True).start()
                self._send({"started": True})
        elif self.path == "/api/scan_folder":
            if STATE.get("running"):
                self._send({"error": "already running"}, 400)
            else:
                p = (body.get("path") or "").strip()
                if not p or not os.path.isdir(p):
                    self._send({"error": "not a folder: " + p}, 400)
                else:
                    types = body.get("types") or None
                    if isinstance(types, list) and not types:
                        types = None
                    threading.Thread(
                        target=run_scan,
                        kwargs={"type_filter": types, "folder_override": p},
                        daemon=True).start()
                    self._send({"started": True})
        elif self.path == "/api/cancel":
            if STATE.get("running"):
                STATE["cancel"] = True
                self._send({"canceling": True})
            else:
                self._send({"canceled": False, "error": "no scan running"})
        elif self.path == "/api/reindex":
            if STATE.get("running"):
                self._send({"error": "scan already running"}, 400)
            else:
                # Pre-backup before destructive reindex
                backup_path = create_backup("pre_reindex")
                threading.Thread(target=run_scan, kwargs={"full": True},
                                 daemon=True).start()
                self._send({"started": True, "backup": backup_path})
        elif self.path == "/api/add":
            self._send(pick_folder_and_register())
        elif self.path == "/api/addpath":
            types = body.get("types")  # list or None
            self._send(register_root((body.get("path") or "").strip(), types=types))
        elif self.path == "/api/remove":
            p = (body.get("path") or "").strip()
            purge = bool(body.get("purge"))
            conn = connect()
            # Check if it's a registered root
            if conn.execute("SELECT 1 FROM roots WHERE path=?", (p,)).fetchone():
                self._send(remove_root(p, purge=purge))
            else:
                # It's a subfolder or ad-hoc path
                self._send(remove_folder(p))
        elif self.path == "/api/removefile":
            self._send(remove_file((body.get("path") or "").strip()))
        elif self.path == "/api/restore":
            backup_path = (body.get("path") or "").strip()
            if not backup_path:
                self._send({"restored": False, "error": "no backup path given"}, 400)
            else:
                self._send(restore_backup(backup_path))
        elif self.path == "/api/backup":
            reason = (body.get("reason") or "manual").strip()
            backup_path = create_backup(reason)
            if backup_path:
                self._send({"created": True, "path": backup_path})
            else:
                self._send({"created": False, "error": "backup failed"}, 500)
        elif self.path == "/api/backup/delete":
            # Accept {"path": "..."} (single) or {"paths": [...]} (batch delete)
            raw = body.get("paths")
            if isinstance(raw, list):
                paths = [str(x).strip() for x in raw if str(x).strip()]
            else:
                single = (body.get("path") or "").strip()
                paths = [single] if single else []
            if not paths:
                self._send({"deleted": False, "error": "no path given"}, 400)
            else:
                deleted, errors = [], []
                for backup_path in paths:
                    try:
                        p = Path(backup_path)
                        if not p.exists():
                            errors.append(f"{p.name}: not found")
                        elif not str(p).startswith(str(BACKUP_DIR)):
                            errors.append(f"{p.name}: not a backup file")
                        else:
                            p.unlink()
                            deleted.append(backup_path)
                    except Exception as e:
                        errors.append(f"{backup_path}: {e}")
                resp = {"deleted": bool(deleted), "count": len(deleted),
                        "paths": deleted, "errors": errors}
                if not deleted and errors:
                    resp["error"] = errors[0]
                self._send(resp)
        elif self.path == "/api/setroot":
            self._send(set_root_enabled((body.get("path") or "").strip(),
                                        bool(body.get("enabled"))))
        elif self.path == "/api/reveal":
            p = body.get("path", "")
            if p and os.path.exists(p):
                subprocess.run(["open", "-R", p], check=False)
                self._send({"ok": True})
            else:
                self._send({"ok": False, "error": "file not found"}, 404)
        elif self.path == "/api/editkw":
            p = (body.get("path") or "").strip()
            kw = (body.get("keywords") or "").strip()
            if not p:
                self._send({"ok": False, "error": "no path"}, 400)
                return
            conn = connect()
            cur = conn.execute("UPDATE files SET keywords=? WHERE path=?",
                               (kw, p))
            conn.commit()
            if cur.rowcount:
                self._send({"ok": True, "keywords": kw})
            else:
                self._send({"ok": False, "error": "not found"}, 404)
        elif self.path == "/api/reanalyze":
            p = (body.get("path") or "").strip()
            if not p:
                self._send({"ok": False, "error": "no path"}, 400)
                return
            if not os.path.exists(p):
                self._send({"ok": False, "error": "file not found"}, 404)
                return
            conn = connect()
            if index_one(conn, p):
                row = conn.execute(
                    "SELECT description, keywords FROM files WHERE path=?",
                    (p,)).fetchone()
                self._send({"ok": True, "description": row["description"] if row else "",
                            "keywords": row["keywords"] if row else ""})
            else:
                self._send({"ok": False, "error": "reanalyze failed"}, 500)
        else:
            self._send({"error": "not found"}, 404)


def cmd_serve():
    conn = connect()
    ensure_schema(conn)
    n = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    roots = [r["path"] for r in conn.execute("SELECT path FROM roots")]

    server = None
    port = None
    for p in PORTS:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError:
            continue
    if not server:
        print("Could not bind a port (8765-8769 all busy).", file=sys.stderr)
        sys.exit(1)

    url = f"http://127.0.0.1:{port}"
    print(f"Asset Manager is running at {url}   (Ctrl+C to stop)")
    print(f"Indexed assets: {n}")
    if roots:
        print("Folders:")
        for r in roots:
            print(f"  - {r}")
    else:
        print("No folders registered yet — click “＋ Add Folder” in the web page,\n"
              "or run:  python3 asset_manager.py add '/path/to/your/assets'")
    if n == 0 and roots:
        print("Index is empty — starting initial scan in the background...")
        threading.Thread(target=run_scan, daemon=True).start()
    if sys.stdout.isatty():
        subprocess.run(["open", url], check=False)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


# -------------------------------------------------------------------- cli ---


def cmd_add(path):
    root = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(root):
        print(f"Not a folder: {root}", file=sys.stderr)
        sys.exit(1)
    conn = connect()
    ensure_schema(conn)
    conn.execute("INSERT OR IGNORE INTO roots (path) VALUES (?)", (root,))
    conn.commit()
    print(f"Registered: {root}")
    print("Run 'python3 asset_manager.py scan' to index it.")


def cmd_remove(path):
    """CLI remove = permanent purge. The UI × only hides (index kept)."""
    res = remove_root(path, purge=True)
    if not res["removed"]:
        print(res.get("error", "not registered"), file=sys.stderr)
        sys.exit(1)
    print(f"Purged: index entries deleted ({res['count']} files).")
    conn = connect()
    ensure_schema(conn)
    print("Remaining folders:")
    for r in conn.execute("SELECT path FROM roots ORDER BY path"):
        print(f"  - {r['path']}")


def cmd_roots():
    conn = connect()
    ensure_schema(conn)
    for r in conn.execute("SELECT path, enabled FROM roots ORDER BY path"):
        print(r["path"] + ("" if r["enabled"] else "   (hidden — re-add to show)"))


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "add" and len(sys.argv) > 2:
        cmd_add(sys.argv[2])
    elif cmd == "remove" and len(sys.argv) > 2:
        cmd_remove(sys.argv[2])
    elif cmd == "roots":
        cmd_roots()
    elif cmd == "scan":
        conn = connect()
        ensure_schema(conn)
        if not conn.execute("SELECT COUNT(*) FROM roots").fetchone()[0]:
            print("No folders registered. Use: python3 asset_manager.py add <folder>")
            sys.exit(1)
        print("Scanning (new/changed files only)...")
        run_scan(full=False, progress=cli_progress, log=cli_log)
        last = STATE["last"] or {}
        if last:
            print(f"\nDone in {last['seconds']}s — "
                  f"{last['added']} added, {last['updated']} updated, "
                  f"{last['renamed']} renamed, {last['removed']} removed, "
                  f"{last['failed']} failed")
    elif cmd == "reindex":
        print("Full re-index: re-running the model on every file...")
        run_scan(full=True, progress=cli_progress, log=cli_log)
        last = STATE["last"] or {}
        if last:
            print(f"\nDone in {last['seconds']}s — "
                  f"{last['added']} indexed, {last['failed']} failed")
    elif cmd == "serve":
        cmd_serve()
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
