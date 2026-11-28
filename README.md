# Asset Manager

A local, read-only index of your media assets so you can find any video, image,
or SFX by typing keywords — built for video editors.

## First time

Double-click **Start Asset Manager.command**, then click **＋ Add Folder** in the
page and pick a folder — it indexes automatically. (CLI alternative:
`python3 asset_manager.py add "/path/to/your/assets folder"` then
`python3 asset_manager.py scan`.)

Then search at http://127.0.0.1:8765 in your browser.

## Everyday use

| Action | How |
|---|---|
| Search | Type in the search box. Best matches first. Filter by Video / Image / Audio. |
| Get the file into your editor | Click **Reveal in Finder**, then drag it to your timeline. **Copy Path** also works. |
| New / renamed / changed files | Click **Refresh Index** (or run `python3 asset_manager.py scan`). Renames are detected without re-running the model — including **a renamed parent folder**: after renaming, just **＋ Add Folder** the folder at its new path and everything relocates instantly (zero model calls, whatever order you scan/re-add in). A folder that's temporarily missing (unmounted drive, mid-rename) is never purged — its index is kept until you re-add it or remove it explicitly. |
| Add another folder | Click **＋ Add Folder** (native macOS picker) — it indexes automatically and other folders are untouched. Nested folders merge automatically: a new parent adopts its already-indexed subfolders with **no re-scan**, and adding a folder that's inside a registered one is recognized as already covered. |
| Hide / show a folder | In the **FOLDERS sidebar**: uncheck its checkbox to hide its results, check to show again — the index is always **kept**, so re-checking is instant (it also rescans for changes). |
| Browse inside a folder | The sidebar shows the full folder tree with file counts — click any folder to filter the search results to it (click ✕ on the filter chip or the folder again to clear). |
| Permanently forget a folder | `python3 asset_manager.py remove "<folder>"` (CLI) purges its index entries. |
| Everything re-described | Click **☠ Kill & Reindex** at the bottom-left of the screen (in the taskbar), or run `python3 asset_manager.py reindex`. Re-describes every file — slow, so it asks for confirmation first. |

## How it works

- **Video** — middle frame → ffmpeg (512px JPEG) → local `qwen2.5vl:3b` via Ollama → description + keywords.
- **Image** — same, resized with macOS `sips` (handles HEIC).
- **Audio** — filename words only, cleaned of junk (`v2`, `final`, `1080p`, `IMG_`, …).
- Storage: one SQLite file (`asset_index.db`) with full-text search. No servers, nothing installed.
- Your files are never touched; everything is read-only.

## Notes

- Registered folders are stored in the database; add as many as you like.
  Remove one with `python3 asset_manager.py remove "<folder>"`.
- If an external drive is unmounted during a scan, its files are kept (not wiped).
- Knobs live at the top of `asset_manager.py`: model name, frame size, port,
  supported extensions, junk-word list.
