# Antigravity Backup & Restore Studio

Ein universelles, plattformübergreifendes Backup- und Wiederherstellungs-Tool (**Windows, macOS & Linux**, **0 externe Abhängigkeiten** — nur Python 3.9+ Standardbibliothek) für alle Antigravity-Projekte, Chats, Subagent-Verläufe, Artefakte, Plugins, Themes, MCP-Konfigurationen und Einstellungen.

## Features

- **Alles selektiv wählbar** — sowohl beim **Backup** als auch beim **Restore**:
  - **Projekte**: Projekt-Config (`~/.gemini/config/projects/<id>.json`), Projekt-Code-Dateien (mit konfigurierbaren Smart-Ausschlüssen wie `node_modules`, `.venv`, `dist`, `build`) und einzelne Projekt-Chats getrennt wählbar.
  - **Chats & Verläufe**: SQLite-Datenbanken (`conversations/<id>.db` + Legacy `.pb`), Brain/Artefakte/Transkripte (`brain/<id>/`), Annotationen (`annotations/<id>.pbtxt`, inkl. Titel, Pin, Archiv, Star, Preset), `conversation_summaries.db` (inkl. FTS5-Suchindex & Parent-Links) sowie `agyhub_summaries_proto.pb`.
  - **Automatische Subagent-Gruppierung**: Unter-Chats von Subagents/Workflows werden automatisch mit ihrem Haupt-Chat gebündelt.
  - **Projektunabhängige Chats** (`outside-of-project`): einzeln auswählbar.
  - **Globale Konfiguration**: `config.json`, `mcp_config.json`, `antigravity_state.pbtxt`, globale Rules/Skills/Hooks (`GEMINI.md`, `AGENTS.md`, `rules/`, `skills/`), Sidecars.
  - **Plugins & Themes**: pro Plugin (`config/plugins/`, `plugin_data/`, `secplugins/`).
  - **Extras**: `scratch/`, `brain/tempmediaStorage/`, sichere UI-Metadaten (`projectsOrder`, `pinnedProjectIds`, `pinned_conversations_order`, Artefakt-Kommentare).
- **Live-Backup sicher**: Verwendet die atomare SQLite Online-Backup-API (`sqlite3.Connection.backup()`), sodass WAL-Datenbanken auch bei laufendem Antigravity konsistent gesichert werden.
- **Selektiver Merge ohne Datenverlust**: Beim Wiederherstellen einzelner Projekte/Chats werden bestehende lokale Projekte und Chats **nicht** gelöscht — Datenbanken (`conversation_summaries.db`, FTS5-Index, `agyhub_summaries_proto.pb`, `app_storage.json`) werden gezielt zusammengeführt.
- **Pfad-Umleitung (PC-Wechsel / neuer Ordner)**: Projektpfade lassen sich beim Restore frei anpassen — das Tool schreibt `folderUri`, `workspace_uris`, FTS-Einträge und eingebettete URIs im Protobuf-Blob (`raw_summary` / `agyhub_summaries_proto.pb`) verlustfrei um.
- **Sicherheit & Integrität**:
  - OAuth-Tokens, Cookies, Zugangsdaten und Browser-Caches werden **niemals** mitgesichert.
  - Automatischer **Sicherheits-Snapshot** vor jedem Restore in `~/.gemini/antigravity-restore-safety/`.
  - **Dry-Run Vorschau** vor dem Schreiben.
  - **Integritätsprüfung (`verify`)** über SHA-256 Prüfsummen jeder Datei + SQLite `PRAGMA integrity_check`.
- **Chat-Vorschau & Markdown-Export**: Chats vor dem Backup oder direkt aus einer `.agbackup.zip`-Datei lesen und als `.md` exportieren.
- **Portables Format**: Wahlweise als einzelne `.agbackup.zip` (ZIP64, komprimiert oder unkomprimiert) oder als offener Ordner (ideal für NAS/Cloud/rsync).

## Schnellstart

### Grafische Oberfläche (Web-UI im Browser)

- **Windows**: Doppelklick auf `Antigravity-Backup.bat` (findet automatisch Python/uv)
- **macOS / Linux**: `./antigravity-backup.sh`
- **Direkt per Python**: `python antigravity_backup.py gui`

Die Oberfläche öffnet sich lokal unter `http://127.0.0.1:8765` (nur lokal erreichbar, mit CSRF-Sitzungsschutz).

### Kommandozeile (CLI)

```bash
# 1. Alles scannen und anzeigen
Antigravity-Backup.bat scan

# 2. Vollständiges Backup erstellen (ZIP in ~/Documents/Antigravity-Backups)
Antigravity-Backup.bat backup --note "Vor Windows-Neuinstallation"

# 3. Nur ein bestimmtes Projekt + einen bestimmten Chat sichern (ohne Code-Dateien)
Antigravity-Backup.bat backup --project "MyProject" --chat "Setup Guide" --no-project-files

# 4. Backup-Inhalt inspizieren und mit lokalem Stand vergleichen
Antigravity-Backup.bat inspect "C:\Pfad\zu\backup.agbackup.zip"

# 5. Integrität prüfen (SHA-256 + SQLite PRAGMA integrity_check)
Antigravity-Backup.bat verify "C:\Pfad\zu\backup.agbackup.zip"

# 6. Selektiver Restore mit Dry-Run Vorschau und Pfad-Umleitung
Antigravity-Backup.bat restore "C:\Pfad\zu\backup.agbackup.zip" \
  --project "MyProject" \
  --remap "MyProject=D:\Projects\MyProject" \
  --conflict overwrite \
  --dry-run

# 7. Einzelnen Chat als Markdown exportieren (lokal oder aus Backup)
Antigravity-Backup.bat export-chat <conversation-uuid> --backup "backup.agbackup.zip" -o chat.md
```

## Hinweis zur Wiederherstellung

Wenn Antigravity während eines Restores geöffnet ist, starte Antigravity danach einmal neu (oder schließe es vor dem Restore), damit der Language Server und die Hub-Oberfläche alle wiederhergestellten Projekte, Chats und Pins direkt einlesen.
