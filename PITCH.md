# 🎬 Asset Manager — What Is This Product?

**A local-first, AI-powered search engine for your media folders.**
Point it at your footage, SFX, music and image folders — it builds a searchable
index that understands *what's inside your files*, not just what they're named.
Runs 100% on your own machine. No cloud. No subscription. No upload.

---

## 💔 The Problem

Video editors, motion designers and content creators drown in media files.

A typical working library looks like this:

- Thousands of stock clips named `10396265-hd_1280_720_25fps.mp4`
- SFX packs with 1,000+ WAVs buried five folders deep
- Overlays, icons, PNG packs, music beds, b-roll — spread across external drives

**And you can't find any of it when you need it.**

| Today's options | Why they fail |
|---|---|
| **Finder / Explorer search** | Searches *filenames only*. A clip named `10396265-hd_1280_720_25fps.mp4` is invisible to the query "city night traffic" — even if that's exactly what it shows. |
| **Folder archaeology** | You remember *roughly* where it is. You scroll. You open 40 files. You give up and re-download from stock. |
| **Cloud DAMs** (Bynder, Brandfolder, etc.) | Built for marketing *teams*, priced for enterprises ($$$/seat), and require **uploading your entire library** to someone else's servers. |
| **Desktop cataloguers** | Dated UIs, paid licences, no real content understanding — still filename-based. |

**The core mismatch:** files are *visual*, but search has been *textual*.
Your operating system has no idea what's inside your videos.

---

## ✅ The Solution

**Asset Manager** scans your folders and builds a private index with real
understanding of the content:

1. **Scans** your media folders (video, image, audio) — read-only, never touches your files
2. **Extracts the middle frame** of every video with `ffmpeg`
3. **Describes it with a local AI vision model** (Ollama + Qwen2.5VL) —
   "aerial shot of city at night, neon signs, wet road"
4. **Tokenizes audio filenames** into searchable keywords
5. **Serves a fast local web UI** — type a query, get ranked results instantly

Search for **"rain on window"** and get the clip whose filename says nothing
but whose *content* is exactly that.

```
┌──────────────────────────────────────────────────────────┐
│  🔍 rain on window                    [🎬 Video] [🖼 Image] [🎵 Audio] │
├──────────────┬───────────────────────────────────────────┤
│ 🎬 Folder    │  🎬 street_pov.mp4                       │
│   Tree       │     "POV driving through rainy city       │
│              │      street, wipers moving, neon blur"    │
│  sounds 1036 │  🖼 rain_window.png                      │
│  b-rolls  668│     "close-up of raindrops on glass,      │
│  Pictures 330│      bokeh city lights behind"            │
│  ...         │  🎵 rain_ambience.wav                    │
│              │     "rain, ambience, soft, atmospheric"   │
└──────────────┴───────────────────────────────────────────┘
```

---

## 🎯 Who It's For

- **Video editors & YouTubers** with growing stock-footage and SFX libraries
- **Motion designers** sitting on 10k+ PNGs, overlays and icon packs
- **Podcasters / musicians** with sample libraries and stem folders
- **Anyone** who has ever thought *"I know I have the perfect clip somewhere…"*

---

## 🌟 Key Features

### Search that understands content
- **AI descriptions** of every video frame and image (local vision model)
- **Full-text search** with BM25 ranking (name ×10, description ×3, keywords ×6)
- **Type filters** — toggle Video / Image / Audio, any combination
- **Folder scoping** — search inside one folder or the whole library
- **Duplicates finder** — spot same-name + same-size copies across folders

### Built for real libraries
- **Folder tree sidebar** showing *every* folder on disk — indexed or not
- **Incremental scans** — only new/changed files are processed (size + mtime)
- **Nested folders merge automatically** — add a parent, children are adopted; no duplicates, no re-scans
- **Hide, don't delete** — remove a folder from view and its index stays; re-add is instant
- **Selective scanning** — choose which types (video/image/audio) to index per folder
- **Cancel anytime** — stop a scan mid-flight
- **Per-asset keyword editor** — fix or enrich any description yourself
- **Reanalyze button** — re-run the AI on a single file
- **Automatic backups** — snapshot before/after scans, one-click restore, multi-select delete

### Zero-friction operation
- **Double-click to run** — `Start Asset Manager.command`, opens in your browser
- **Nothing to install** — no `pip install`, no Node, no database server
- **Win95-inspired UI** with a modern dark mode (because editors work at night)

---

## 🛠️ Tech Stack

Deliberately **the lightest possible stack** — it runs on a bare machine with
Python and ffmpeg, and not much else.

| Layer | Technology | Why |
|---|---|---|
| **Runtime** | Python 3 **standard library only** | Zero third-party dependencies. No pip. No virtualenv. No package rot. |
| **Storage** | **SQLite** with **FTS5** full-text index | Single portable file (`asset_index.db`). BM25 ranking built in. Crash-safe (WAL). |
| **Media probing** | **ffmpeg / ffprobe** | Industry-standard frame extraction — grabs the representative middle frame of each video. |
| **AI understanding** | **Ollama** running **Qwen2.5VL (3B)** locally | Vision-language model runs on your own GPU/CPU (tested on Apple Silicon M1 Pro, ~3–6 s/frame). **Your media never leaves the machine.** |
| **Backend** | Python `http.server` — hand-rolled JSON API | ~30 endpoints. No Flask/FastAPI needed for a local tool. |
| **Frontend** | Single **`index.html`** — vanilla HTML/CSS/JS | No framework, no build step, no bundler. Win95-style CSS design system with CSS variables for theming. |
| **Launch** | Double-click `.command` script | Starts the server and opens the browser. That's the whole install. |

### Architecture at a glance

```
  Your folders (read-only)
        │
        ▼
  Scanner (os.walk, incremental by size+mtime)
        │  middle frame per video
        ▼
  ffmpeg ──► frame ──► Ollama (qwen2.5vl:3b) ──► description + keywords
        │
        ▼
  SQLite + FTS5  (asset_index.db — one file, fully portable)
        │
        ▼
  Local HTTP API (127.0.0.1:8765)
        │
        ▼
  Browser UI — Win95 retro theme / dark mode
```

---

## 🏆 Why It Wins

| | Asset Manager | Cloud DAM | Finder search | Desktop cataloguers |
|---|---|---|---|---|
| Understands visual content | ✅ AI descriptions | 💰 expensive add-on | ❌ | ❌ |
| Runs fully offline | ✅ | ❌ | ✅ | ✅ |
| Zero cost | ✅ | ❌ $/seat/mo | ✅ | ❌ licence |
| Nothing uploaded | ✅ | ❌ | ✅ | ✅ |
| Instant install | ✅ double-click | ❌ | — | ❌ |
| Handles 10k+ files | ✅ incremental | ✅ | ⚠️ slow | ⚠️ |
| Privacy-safe | ✅ local model | ❌ | ✅ | ✅ |

**The pitch in one line:**
> *Spotlight for creators — but it actually knows what your files look like,
> costs nothing, and keeps every byte on your machine.*

---

## 📦 Product Facts

- **Format:** local web app (Python server + browser UI)
- **Ports:** runs on `127.0.0.1:8765` (localhost only — never exposed)
- **Data:** one SQLite file you own; backups are plain `.db` snapshots
- **Model:** any Ollama-compatible VLM (tested: `qwen2.5vl:3b` on M1 Pro Metal)
- **Indexing speed:** ~3–6 s per video/image (vision call); audio is filename-only and near-instant
- **Maturity:** battle-tested against a real 1,600+ file production library —
  with hardened data-safety: never deletes source media, auto-backups before
  risky operations, restore protection during scans, and a regression test suite

---

## 🚀 The Bottom Line

Creative work is drowning in files, and every existing solution either costs
money, leaks your library to the cloud, or still can't answer the only question
that matters: ***"where was that clip?"***

**Asset Manager answers it — locally, instantly, for free.**
