# Asset Manager

A local, read-only index of your media assets so you can find any video, image,
or SFX by typing keywords — built for video editors.

## First time

Double-click **Asset Manager.app** (or **Start Asset Manager.command**), then click **＋ Add Folder** in the
page and pick a folder — it indexes automatically. (CLI alternative:
`python3 asset_manager.py add "/path/to/your/assets folder"` then
`python3 asset_manager.py scan`.)

Then search at http://127.0.0.1:8765 in your browser.

## Everyday use

| Action | How |
|---|---|
| Search | Type in the search box (press `/` to jump there, Esc to clear). See **Searching** below. |
| Get the file into your editor | Click **Reveal in Finder**, then drag it to your timeline. **Copy Path** also works. |
| New / renamed / changed files | Click **Refresh Index** (or run `python3 asset_manager.py scan`). Renames are detected without re-running the model — including **a renamed parent folder**: after renaming, just **＋ Add Folder** the folder at its new path and everything relocates instantly (zero model calls, whatever order you scan/re-add in). A folder that's temporarily missing (unmounted drive, mid-rename) is never purged — its index is kept until you re-add it or remove it explicitly. |
| Add another folder | Click **＋ Add Folder** (native macOS picker) — it indexes automatically and other folders are untouched. Nested folders merge automatically: a new parent adopts its already-indexed subfolders with **no re-scan**, and adding a folder that's inside a registered one is recognized as already covered. |
| Hide / show a folder | In the **FOLDERS sidebar**: uncheck its checkbox to hide its results, check to show again — the index is always **kept**, so re-checking is instant (it also rescans for changes). |
| Browse inside a folder | The sidebar shows the full folder tree with file counts — click any folder to filter the search results to it (click ✕ on the filter chip or the folder again to clear). |
| Permanently forget a folder | `python3 asset_manager.py remove "<folder>"` (CLI) purges its index entries. |
| Everything re-described | Click **☠ Kill & Reindex** at the bottom-left of the screen (in the taskbar), or run `python3 asset_manager.py reindex`. Re-describes every file — slow, so it asks for confirmation first. |

## Searching

| Type | Finds |
|---|---|
| `mosque night` | Assets matching **both** words. Partial matches are one click away (**Also show … partial matches**). |
| `car` / `cars`, `pray` / `praying`, `woman` / `women` | Word forms are treated alike. |
| `swoosh`, `masjid`, `cash` | Synonyms (also finds whoosh/woosh, mosque, money). Edit `SYNONYM_GROUPS` in `asset_search.py` to add your own. |
| `mosqe`, `nigth` | Typos are corrected, and the page says what it searched for. |
| `ball tipping` | Also finds glued names such as `RedBalltippingdown.mov`. |
| `nasheed`, `risers` | Folder names count too (from the added folder downwards). |
| `vertical`, `4k`, `video` | Orientation, 4K and file type work as words. |
| `"black background"` | That exact phrase. |
| `car -night`, `-"sound effect"` | Leave results out. |

Audio files are not described by the model, so they are found by file and folder names only.

## How it works

- **Video** — middle frame → ffmpeg (512px JPEG) → local `qwen2.5vl:3b` via Ollama → description + keywords.
- **Image** — same, resized with macOS `sips` (handles HEIC).
- **Audio** — filename words only, cleaned of junk (`v2`, `final`, `1080p`, `IMG_`, …).
- Storage: one SQLite file (`asset_index.db`). Search runs in memory (`asset_search.py`). No servers, nothing installed.
- Tests: `python3 test_search.py`, `python3 test_counts.py` and `python3 test_startup.py`.
- Your files are never touched; everything is read-only.

## Notes

- Opening the app again is always safe: it shows the server that is already
  running, replaces one that is stuck, and never starts a second one. If it
  cannot start, it says why; details are in `~/Library/Logs/AssetManager.log`.
- Closing the page does not stop the server. Use the Quit button on the page,
  for example after changing the code, so the next start loads the new code.
- Registered folders are stored in the database; add as many as you like.
  Remove one with `python3 asset_manager.py remove "<folder>"`.
- If an external drive is unmounted during a scan, its files are kept (not wiped).
- Knobs live at the top of `asset_manager.py`: model name, frame size, port,
  supported extensions, junk-word list.
