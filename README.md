# Antigravity Backup Studio

> **Universal selective backup & restore tool for Google Antigravity** — back up and selectively restore projects (including source files), conversations, subagent threads, artifacts, plugins, themes, MCP configs, and settings.

![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-3ddc97)
![Platforms](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-52c4ff)
![License: MIT](https://img.shields.io/badge/License-MIT-e08b3e)

Built with **100% Python standard library** — no `pip install`, no Node.js, no build step. Includes both a **clean local browser Web UI** (with instant `EN | DE` language switching) and a **scriptable CLI**.

---

## Use Cases

- **PC Migration & OS Reinstall** — Move your entire Antigravity setup (projects, codebases, chat histories, artifacts, MCP servers, themes, and plugins) to a new Windows, macOS, or Linux machine with automatic **path remapping**.
- **Selective Project Archiving** — Archive a single finished project together with its exact conversation history, plans, walkthroughs, and subagent runs — without including unrelated chats or global settings.
- **Cherry-Pick Restore Without Overwriting** — Pull back a single deleted chat or project from an older backup onto an active machine; existing local projects and conversations are preserved via selective SQLite & Protobuf merging.
- **Pre-Refactor Safety Checkpoints** — Take a quick verified snapshot before major agent runs, big refactors, or Antigravity updates, and preview changes with `--dry-run` before restoring.
- **Offline Chat Reading & Knowledge Export** — Browse conversations directly inside `.agbackup.zip` archives and export full transcripts to clean Markdown (`.md`).
- **Automated Scheduled Backups** — Run headless CLI backups (ZIP64 or uncompressed folder mode) via Windows Task Scheduler, `cron`, NAS sync, or cloud storage (Google Drive, OneDrive, iCloud, Syncthing).

---

## Key Features

- **Granular Selection (Backup & Restore)** — Toggle individual projects (separately for config, workspace files, and each chat), standalone chats, global configs, plugins/themes, and extras.
- **Live-Safe SQLite Backups** — Uses SQLite's online `Connection.backup()` API so WAL-mode conversation databases are backed up atomically with zero corruption even while Antigravity is running.
- **Lossless Selective Merging** — Restoring individual chats merges rows into `conversation_summaries.db`, the FTS5 search index (`conversations_fts`), `conversation_parents`, `agyhub_summaries_proto.pb`, and `app_storage.json` without wiping existing local data.
- **Cross-Machine Path Remapping** — Change any project's target directory during restore; `folderUri`, `workspace_uris`, FTS workspace fields, artifact comments, and embedded URIs inside binary Protobuf `raw_summary` blobs are rewritten cleanly.
- **Smart File Exclusions** — Choose between **Smart** (automatically skips `node_modules`, `.venv`, `dist`, `build`, `__pycache__`, `target/debug`, etc. while keeping `.git` and `.agents`), **Full (100% of files)**, or **Custom** glob patterns.
- **Safety & Integrity Built In**:
  - **Pre-restore safety snapshot** automatically saved to `~/.gemini/antigravity-restore-safety/`.
  - **Dry-run preview** showing every project, file, conflict, and remapped path before touching disk.
  - **SHA-256 + SQLite `PRAGMA integrity_check`** verification for every backup archive.
  - **Security by design** — OAuth tokens, credentials, cookies, and browser caches are never backed up.

---

## What Gets Backed Up (and What Doesn't)

| Category | Included Items |
| :--- | :--- |
| **Projects** | `~/.gemini/config/projects/<id>.json` + linked workspace directories on disk (configurable Smart / Full / Custom exclusions) |
| **Conversations** | `conversations/<id>.db` (+ legacy `.pb`), `brain/<id>/` (artifacts, transcripts, scratch, uploads), `annotations/<id>.pbtxt`, `conversation_summaries.db` subset, FTS5 search index, `agyhub_summaries_proto.pb` entries, linked subagent child chats |
| **Global Config** | `config.json`, `mcp_config.json`, `antigravity_state.pbtxt`, global rules/skills/hooks (`GEMINI.md`, `AGENTS.md`, `rules/`, `skills/`, `hooks.json`), sidecars |
| **Plugins & Themes** | `~/.gemini/config/plugins/<name>/`, `~/.gemini/antigravity/plugin_data/<name>/`, `secplugins/<name>/` |
| **Extras** | `~/.gemini/antigravity/scratch/`, `brain/tempmediaStorage/`, safe allowlisted UI layout/pins/comments from `app_storage.json` |
| **Always Excluded** | `mcp_oauth_tokens.json`, `credential-user-scope`, cookies, browser caches, logs, crash dumps, binaries |

---

## Quick Start

### 1. Clone or Download

```bash
git clone https://github.com/JxstNex0/antigravity-backup.git
cd antigravity-backup
```

### 2. Launch the Browser Web UI (Recommended)

- **Windows:** Double-click `Antigravity-Backup.bat` *(auto-detects Python 3 or `uv`)*
- **macOS / Linux:**
  ```bash
  chmod +x antigravity-backup.sh
  ./antigravity-backup.sh
  ```
- **Direct Python:**
  ```bash
  python3 antigravity_backup.py
  ```

The studio opens locally at `http://127.0.0.1:8765` (loopback-only with per-session CSRF protection). Use the **`EN | DE`** toggle in the top-right header anytime to switch between English and German.

---

## CLI Usage

Every feature is also available headless for scripts and automation:

```bash
# Scan and inspect your local Antigravity installation
python3 antigravity_backup.py scan

# Create a full verified ZIP backup (stored in ~/Documents/Antigravity-Backups by default)
python3 antigravity_backup.py backup --note "Before OS upgrade"

# Selective backup: one project (without workspace files) + one specific chat
python3 antigravity_backup.py backup \
  --project "MyProject" \
  --chat "Architecture Planning" \
  --no-project-files

# Create an uncompressed folder backup (ideal for rsync / NAS / cloud sync)
python3 antigravity_backup.py backup --format folder -o ./backups/latest

# Inspect a backup archive and compare against local projects/chats
python3 antigravity_backup.py inspect path/to/backup.agbackup.zip

# Verify SHA-256 checksums and SQLite integrity of all databases
python3 antigravity_backup.py verify path/to/backup.agbackup.zip

# Selective restore with dry-run preview and path remapping to a new folder
python3 antigravity_backup.py restore path/to/backup.agbackup.zip \
  --project "MyProject" \
  --remap "MyProject=/new/path/MyProject" \
  --conflict overwrite \
  --dry-run

# Export a conversation transcript to Markdown (live or directly from a backup)
python3 antigravity_backup.py export-chat <conversation-uuid> \
  --backup path/to/backup.agbackup.zip \
  -o chat-transcript.md
```

Run `python3 antigravity_backup.py <command> --help` for all options.

---

## Auto-Detection & Manual Paths Guide

Antigravity Backup Studio **automatically detects** standard Antigravity installations on **Windows, macOS, and Linux**.

If your installation is in a non-standard location — or you are recovering data from an old/external hard drive — you can set the paths manually at any time:

- **In the Browser Web UI:** Click **`Paths`** in the top-right header (includes live folder health badges, native Browse pickers, 1-click Auto-Detect reset, and a built-in OS guide).
- **Via CLI flags:** `--gemini-dir <path>` and `--appdata-dir <path>`
- **Via environment variables:** `ANTIGRAVITY_GEMINI_DIR` and `ANTIGRAVITY_APPDATA_DIR`

### Where Antigravity Stores Its Data

| OS | Main Data Folder (`.gemini` — required) | App UI Folder (`Antigravity` — optional) | How to Open Quickly |
| :--- | :--- | :--- | :--- |
| **Windows** | `%USERPROFILE%\.gemini` *(e.g. `C:\Users\<Name>\.gemini`)* | `%APPDATA%\Antigravity` *(e.g. `C:\Users\<Name>\AppData\Roaming\Antigravity`)* | Press `Win + R`, paste `%USERPROFILE%\.gemini`, press Enter |
| **macOS** | `~/.gemini` | `~/Library/Application Support/Antigravity` | In Finder press `Cmd + Shift + G` and enter `~/.gemini` (use `Cmd + Shift + .` to show hidden dot-folders) |
| **Linux** | `~/.gemini` | `$XDG_CONFIG_HOME/Antigravity` or `~/.config/Antigravity` | Open `~/.gemini` in your file manager or terminal |

> **Tip:** If you accidentally select `.gemini/antigravity` instead of `.gemini`, the tool detects this automatically and steps up to `.gemini`.

---

## Project Structure

```text
antigravity-backup/
├── agbackup/
│   ├── paths.py           # Cross-platform path detection, file:// URI mapping & process check
│   ├── protobuf_wire.py   # Zero-dependency Protobuf wire codec for Hub summary cache & URI rewriting
│   ├── exclude.py         # Smart/Full/Custom workspace file exclusion rules
│   ├── scanner.py         # Antigravity project, chat tree, plugin & config scanner
│   ├── backup.py          # Atomic SQLite online backup & ZIP64 / Folder archive writer
│   ├── verify.py          # SHA-256 & SQLite PRAGMA integrity_check verifier
│   ├── restore.py         # Selective restore, dry-run, safety snapshot & DB/Protobuf merger
│   ├── cli.py             # Full CLI interface
│   ├── webui.py           # Local loopback HTTP server & native OS file/folder dialogs
│   └── static/index.html  # Single-page dark-mode Web UI (EN/DE switcher)
├── tests/
│   └── test_backup_restore.py
├── antigravity_backup.py  # Main Python entry point
├── Antigravity-Backup.bat # Windows auto-Python launcher
├── antigravity-backup.sh  # macOS / Linux launcher
└── LICENSE                # MIT License
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## Restore Tip

If Antigravity is running while you perform a restore, restart Antigravity afterwards (or close it before restoring) so the language server and UI pick up all restored projects, chats, and pins immediately.

## License

[MIT](LICENSE)
