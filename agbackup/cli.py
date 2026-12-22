"""Command-line interface for Universal Antigravity Backup & Restore Tool."""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import __version__
from .backup import build_default_selection, create_backup
from .paths import default_backup_dir, format_bytes, resolve_paths
from .restore import (
    build_default_restore_selection,
    inspect_backup,
    read_backup_chat_preview,
    restore_backup,
)
from .scanner import (
    read_live_chat_preview,
    render_transcript_markdown,
    scan_installation,
)
from .verify import verify_backup


def _print_progress(ev: Dict[str, Any]) -> None:
    cur = ev.get("current", 0)
    tot = ev.get("total", 0)
    msg = ev.get("message", "")
    prefix = f"[{cur}/{tot}] " if tot else ""
    print(f"  {prefix}{msg}", flush=True)


def _match_project(projects: Sequence[Dict[str, Any]], query: str) -> Optional[Dict[str, Any]]:
    q = query.strip().lower()
    for p in projects:
        if p["id"].lower() == q or p["name"].lower() == q:
            return p
    for p in projects:
        if p["id"].lower().startswith(q) or q in p["name"].lower():
            return p
    return None


def _match_chats(chats: Sequence[Dict[str, Any]], queries: Sequence[str]) -> List[str]:
    matched: List[str] = []
    seen = set()
    for raw in queries:
        q = raw.strip().lower()
        for c in chats:
            cid = c["id"]
            title = (c.get("title") or "").lower()
            if cid.lower() == q or cid.lower().startswith(q) or (q and q in title):
                if cid not in seen:
                    seen.add(cid)
                    matched.append(cid)
    return matched


def _cmd_scan(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.gemini_dir, args.appdata_dir)
    data = scan_installation(
        paths,
        exclude_preset=args.exclude_preset,
        custom_excludes=args.exclude or [],
    )
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    host = data["host"]
    s = data["summary"]
    print(f"Antigravity Installation ({host['os']})")
    print(f"  Gemini-Dir : {host['gemini_dir']}")
    print(f"  AppData    : {host['appdata_dir']}")
    print(f"  Status     : {'LAEUFT GERADE' if host['antigravity_running'] else 'Geschlossen'}")
    print(f"  Gesamt     : {s['project_count']} Projekte | {s['top_level_chat_count']} Chats (+{s['subagent_chat_count']} Subagents) | {s['plugin_count']} Plugins | {s['total_size_human']}")

    print("\nProjekte:")
    for p in data["projects"]:
        tag = " [Sidecar]" if p["is_sidecar"] else ""
        pin = " *" if p["pinned"] else ""
        print(
            f"  - {p['name']}{tag}{pin} ({p['id'][:8]}) | "
            f"Dateien: {format_bytes(p['workspace_size_bytes'])} | "
            f"Chats: {p['chat_count']} (+{p['subagent_chat_count']} Subagents, {format_bytes(p['chats_size_bytes'])})"
        )
        for r in p["resources"]:
            st = "OK" if r["exists"] else "FEHLT"
            print(f"      Ordner [{st}]: {r['local_path']}")
        for c in p["chats"]:
            sub = f" (+{len(c['descendant_ids'])} Subagents)" if c["descendant_ids"] else ""
            print(f"      Chat {c['id'][:8]} | {c['title']} ({c['step_count']} Steps, {format_bytes(c['subtree_size_bytes'])}){sub}")

    if data["standalone_chats"]:
        print("\nProjektunabhaengige Chats:")
        for c in data["standalone_chats"]:
            sub = f" (+{len(c['descendant_ids'])} Subagents)" if c["descendant_ids"] else ""
            print(f"  - {c['id'][:8]} | {c['title']} ({c['step_count']} Steps, {format_bytes(c['subtree_size_bytes'])}){sub}")

    if data["global_config"]:
        print("\nGlobale Konfiguration:")
        for g in data["global_config"]:
            print(f"  - {g['id']}: {g['label']} ({format_bytes(g['size_bytes'])})")

    if data["plugins"]:
        print("\nPlugins & Themes:")
        for pl in data["plugins"]:
            ver = f" v{pl['version']}" if pl["version"] else ""
            print(f"  - {pl['id']}: {pl['name']}{ver} ({format_bytes(pl['size_bytes'])})")

    if data["extras"]:
        print("\nExtras:")
        for ex in data["extras"]:
            print(f"  - {ex['id']}: {ex['label']} ({format_bytes(ex['size_bytes'])})")

    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.gemini_dir, args.appdata_dir)
    scan_data = scan_installation(
        paths,
        exclude_preset=args.exclude_preset,
        custom_excludes=args.exclude or [],
    )

    if args.project or args.chat:
        # Selective CLI mode
        sel: Dict[str, Any] = {
            "projects": {},
            "standalone_chat_ids": [],
            "include_subagents": not args.no_subagents,
            "global_config_ids": [] if (args.no_config or args.only_projects_and_chats) else [g["id"] for g in scan_data["global_config"]],
            "plugin_ids": [] if (args.no_plugins or args.only_projects_and_chats) else [pl["id"] for pl in scan_data["plugins"]],
            "extra_ids": [] if (args.no_extras or args.only_projects_and_chats) else [e["id"] for e in scan_data["extras"]],
        }
        all_top_chats: List[Dict[str, Any]] = list(scan_data["standalone_chats"])
        for p in scan_data["projects"]:
            all_top_chats.extend(p["chats"])

        explicit_chats = set(_match_chats(all_top_chats, args.chat or []))
        for q in args.project or []:
            proj = _match_project(scan_data["projects"], q)
            if not proj:
                print(f"WARNUNG: Projekt nicht gefunden: {q}", file=sys.stderr)
                continue
            p_chats = [c["id"] for c in proj["chats"]]
            if explicit_chats:
                filtered = [cid for cid in p_chats if cid in explicit_chats]
                if filtered:
                    p_chats = filtered
            sel["projects"][proj["id"]] = {
                "include_config": bool(proj.get("has_config", True)),
                "include_files": not args.no_project_files and bool(proj.get("resources")),
                "chat_ids": p_chats,
                "include_subagents": not args.no_subagents,
            }

        # Standalone chats matched by --chat
        if explicit_chats:
            sel["standalone_chat_ids"] = [
                c["id"] for c in scan_data["standalone_chats"] if c["id"] in explicit_chats
            ]
            # Also attach matched chats belonging to unselected projects
            for p in scan_data["projects"]:
                if p["id"] in sel["projects"]:
                    continue
                matched_here = [c["id"] for c in p["chats"] if c["id"] in explicit_chats]
                if matched_here:
                    sel["projects"][p["id"]] = {
                        "include_config": False,
                        "include_files": False,
                        "chat_ids": matched_here,
                        "include_subagents": not args.no_subagents,
                    }
        elif not args.project and not args.no_standalone_chats:
            sel["standalone_chat_ids"] = [c["id"] for c in scan_data["standalone_chats"]]
    else:
        sel = build_default_selection(scan_data)
        sel["include_subagents"] = not args.no_subagents
        for psel in sel["projects"].values():
            if args.no_project_files:
                psel["include_files"] = False
            psel["include_subagents"] = not args.no_subagents
        if args.no_standalone_chats:
            sel["standalone_chat_ids"] = []
        if args.no_config or args.only_projects_and_chats:
            sel["global_config_ids"] = []
        if args.no_plugins or args.only_projects_and_chats:
            sel["plugin_ids"] = []
        if args.no_extras or args.only_projects_and_chats:
            sel["extra_ids"] = []

    if args.output:
        out_path = Path(args.output)
    else:
        bdir = Path(args.backup_dir) if args.backup_dir else default_backup_dir()
        ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        suffix = ".agbackup.zip" if args.format == "zip" else ""
        out_path = bdir / f"antigravity-backup_{ts}{suffix}"

    result = create_backup(
        paths=paths,
        output_path=out_path,
        selection=sel,
        fmt=args.format,
        compress=not args.no_compress,
        exclude_preset=args.exclude_preset,
        custom_excludes=args.exclude or [],
        note=args.note or "",
        progress_cb=None if args.json else _print_progress,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        st = result["stats"]
        print("\nBackup erfolgreich erstellt!")
        print(f"  Pfad      : {result['output_path']}")
        print(f"  Groesse   : {result['archive_size_human']}")
        print(f"  Inhalt    : {st['project_count']} Projekte | {st['chat_count']} Chats | {st['plugin_count']} Plugins | {st['file_count']} Dateien")
        if result["warnings"]:
            print(f"  Warnungen : {len(result['warnings'])}")
            for w in result["warnings"][:10]:
                print(f"    - {w}")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.gemini_dir, args.appdata_dir)
    info = inspect_backup(args.backup_path, paths)
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    print(f"Backup: {info['backup_path']}")
    print(f"  Erstellt : {info['created_at']}")
    print(f"  Quelle   : {info['source_host'].get('os', '')} ({info['source_host'].get('home_dir', '')})")
    if info["note"]:
        print(f"  Notiz    : {info['note']}")
    print(f"  Projekte : {len(info['projects'])}")
    for p in info["projects"]:
        st = "vorhanden" if p["config_exists_locally"] else "NEU"
        print(f"    - {p['name']} ({p['id'][:8]}) [{st}] | Dateien: {'ja' if p['files_included'] else 'nein'} | Chats: {p['chat_count']}")
        for r in p["resources"]:
            print(f"        Originalpfad : {r.get('original_path', '')}")
            print(f"        Zielvorschlag: {r.get('suggested_target_path', '')}")
        for c in p["chats"]:
            cst = "vorhanden" if c["exists_locally"] else "NEU"
            print(f"        Chat {c['id'][:8]} [{cst}] {c['title']}")

    if info["standalone_chats"]:
        print(f"  Unabhaengige Chats ({len(info['standalone_chats'])}):")
        for c in info["standalone_chats"]:
            cst = "vorhanden" if c["exists_locally"] else "NEU"
            print(f"    - {c['id'][:8]} [{cst}] {c['title']}")

    if info["global_config"]:
        print("  Globale Config:", ", ".join(g["id"] for g in info["global_config"]))
    if info["plugins"]:
        print("  Plugins:", ", ".join(pl["id"] for pl in info["plugins"]))
    if info["extras"]:
        print("  Extras:", ", ".join(e["id"] for e in info["extras"]))
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.gemini_dir, args.appdata_dir)
    info = inspect_backup(args.backup_path, paths)

    # Parse --remap entries: "<project_name_or_id>=<new_path>"
    remap_by_pid: Dict[str, str] = {}
    for entry in args.remap or []:
        if "=" not in entry:
            print(f"Ungueltiges --remap Format (erwartet Projekt=Zielpfad): {entry}", file=sys.stderr)
            return 2
        p_query, new_p = entry.split("=", 1)
        proj = _match_project(info["projects"], p_query)
        if not proj:
            print(f"WARNUNG: Projekt fuer --remap nicht gefunden: {p_query}", file=sys.stderr)
            continue
        remap_by_pid[proj["id"]] = new_p.strip()

    if args.project or args.chat:
        sel: Dict[str, Any] = {
            "projects": {},
            "standalone_chat_ids": [],
            "include_subagents": not args.no_subagents,
            "global_config_ids": [] if args.no_config else [g["id"] for g in info["global_config"]] if args.include_config else [],
            "plugin_ids": [] if args.no_plugins else [pl["id"] for pl in info["plugins"]] if args.include_plugins else [],
            "extra_ids": [] if args.no_extras else [e["id"] for e in info["extras"]] if args.include_extras else [],
        }
        all_top: List[Dict[str, Any]] = list(info["standalone_chats"])
        for p in info["projects"]:
            all_top.extend(p["chats"])
        explicit_chats = set(_match_chats(all_top, args.chat or []))

        for q in args.project or []:
            proj = _match_project(info["projects"], q)
            if not proj:
                print(f"WARNUNG: Projekt nicht im Backup gefunden: {q}", file=sys.stderr)
                continue
            remaps = {
                str(r["index"]): (remap_by_pid.get(proj["id"]) or r.get("suggested_target_path") or r.get("original_path") or "")
                for r in proj.get("resources", [])
            }
            p_chats = [c["id"] for c in proj["chats"]]
            if explicit_chats:
                filtered = [cid for cid in p_chats if cid in explicit_chats]
                if filtered:
                    p_chats = filtered
            sel["projects"][proj["id"]] = {
                "restore_config": (not args.no_project_config) and bool(proj.get("config_included")),
                "restore_files": (not args.no_project_files) and bool(proj.get("files_included")),
                "chat_ids": p_chats,
                "include_subagents": not args.no_subagents,
                "target_paths": remaps,
            }

        if explicit_chats:
            sel["standalone_chat_ids"] = [
                c["id"] for c in info["standalone_chats"] if c["id"] in explicit_chats
            ]
            for p in info["projects"]:
                if p["id"] in sel["projects"]:
                    continue
                matched_here = [c["id"] for c in p["chats"] if c["id"] in explicit_chats]
                if matched_here:
                    remaps = {
                        str(r["index"]): (remap_by_pid.get(p["id"]) or r.get("suggested_target_path") or r.get("original_path") or "")
                        for r in p.get("resources", [])
                    }
                    sel["projects"][p["id"]] = {
                        "restore_config": False,
                        "restore_files": False,
                        "chat_ids": matched_here,
                        "include_subagents": not args.no_subagents,
                        "target_paths": remaps,
                    }
    else:
        sel = build_default_restore_selection(info)
        sel["include_subagents"] = not args.no_subagents
        for pid, psel in sel["projects"].items():
            if args.no_project_config:
                psel["restore_config"] = False
            if args.no_project_files:
                psel["restore_files"] = False
            psel["include_subagents"] = not args.no_subagents
            if pid in remap_by_pid:
                for k in list(psel["target_paths"].keys()):
                    psel["target_paths"][k] = remap_by_pid[pid]
        if args.no_standalone_chats:
            sel["standalone_chat_ids"] = []
        if args.no_config:
            sel["global_config_ids"] = []
        if args.no_plugins:
            sel["plugin_ids"] = []
        if args.no_extras:
            sel["extra_ids"] = []

    report = restore_backup(
        backup_path=args.backup_path,
        target_paths=paths,
        selection=sel,
        conflict_mode=args.conflict,
        create_safety_snapshot=not args.no_safety_snapshot,
        dry_run=args.dry_run,
        progress_cb=None if args.json else _print_progress,
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN VORSCHAU" if report["dry_run"] else "RESTORE ABGESCHLOSSEN"
        print(f"\n=== {mode} ===")
        print(f"  Projekte wiederhergestellt : {len(report['projects_restored'])} (uebersprungen: {len(report['projects_skipped'])})")
        print(f"  Projekt-Dateien geschrieben: {report['project_files_written']} (uebersprungen: {report['project_files_skipped']})")
        print(f"  Chats wiederhergestellt    : {len(report['chats_restored'])} (uebersprungen: {len(report['chats_skipped'])})")
        print(f"  Config / Plugins / Extras  : {len(report['global_config_restored'])} / {len(report['plugins_restored'])} / {len(report['extras_restored'])}")
        if report["safety_snapshot_path"]:
            print(f"  Sicherheits-Snapshot       : {report['safety_snapshot_path']}")
        if report["remapped_paths"]:
            print("  Pfad-Umleitungen:")
            for rm in report["remapped_paths"]:
                print(f"    - {rm['project_name']}: {rm['from']} -> {rm['to']}")
        if report["antigravity_running"] and not report["dry_run"]:
            print("\n  HINWEIS: Antigravity laeuft gerade. Bitte Antigravity neu starten, damit alle wiederhergestellten Projekte & Chats erscheinen.")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    result = verify_backup(
        args.backup_path,
        check_sqlite=not args.skip_sqlite,
        progress_cb=None if args.json else _print_progress,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK (Integritaet bestaetigt)" if result["ok"] else f"FEHLER ({result['error_count']} Probleme)"
        print(f"\nPruefung: {status}")
        print(f"  Gepruefte Dateien     : {result['checked_files']}")
        print(f"  Gepruefte Datenbanken : {result['checked_databases']}")
        for err in result["errors"]:
            print(f"  [!] {err}")
    return 0 if result["ok"] else 1


def _cmd_export_chat(args: argparse.Namespace) -> int:
    paths = resolve_paths(args.gemini_dir, args.appdata_dir)
    if args.backup:
        prev = read_backup_chat_preview(args.backup, args.chat_id, max_messages=args.max_messages)
        title = prev.get("title") or args.chat_id
    else:
        prev = read_live_chat_preview(paths, args.chat_id, max_messages=args.max_messages)
        title = args.chat_id
    md = render_transcript_markdown(title, args.chat_id, prev.get("messages") or [])
    if args.output:
        Path(args.output).write_text(md, encoding="utf-8")
        print(f"Exportiert nach: {args.output}")
    else:
        print(md)
    return 0


def _cmd_gui(args: argparse.Namespace) -> int:
    from .webui import run_webui

    paths = resolve_paths(args.gemini_dir, args.appdata_dir)
    bdir = Path(args.backup_dir) if args.backup_dir else default_backup_dir()
    run_webui(
        paths=paths,
        default_backup_folder=bdir,
        port=args.port,
        open_browser=not args.no_browser,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="antigravity-backup",
        description="Universelles Backup- & Restore-Tool fuer Antigravity Projekte, Chats, Artefakte, Plugins & Einstellungen.",
    )
    parser.add_argument("--version", action="version", version=f"antigravity-backup {__version__}")
    parser.add_argument("--gemini-dir", default=None, help="Benutzerdefinierter Pfad zu ~/.gemini")
    parser.add_argument("--appdata-dir", default=None, help="Benutzerdefinierter Pfad zu Antigravity AppData")

    sub = parser.add_subparsers(dest="command")

    # gui
    p_gui = sub.add_parser("gui", help="Startet die grafische Web-Oberflaeche im Browser (Standard)")
    p_gui.add_argument("--port", type=int, default=8765, help="Lokaler Port (Standard: 8765)")
    p_gui.add_argument("--backup-dir", default=None, help="Standard-Backup-Ordner")
    p_gui.add_argument("--no-browser", action="store_true", help="Browser nicht automatisch oeffnen")
    p_gui.set_defaults(func=_cmd_gui)

    # scan
    p_scan = sub.add_parser("scan", help="Zeigt alle gefundenen Projekte, Chats, Configs & Plugins an")
    p_scan.add_argument("--exclude-preset", choices=["smart", "full", "custom"], default="smart")
    p_scan.add_argument("--exclude", action="append", default=[])
    p_scan.add_argument("--json", action="store_true")
    p_scan.set_defaults(func=_cmd_scan)

    # backup
    p_bak = sub.add_parser("backup", help="Erstellt ein vollstaendiges oder selektives Backup")
    p_bak.add_argument("-o", "--output", default=None, help="Zielpfad (.agbackup.zip oder Ordner)")
    p_bak.add_argument("--backup-dir", default=None, help="Ordner fuer automatische Dateinamen")
    p_bak.add_argument("--format", choices=["zip", "folder"], default="zip")
    p_bak.add_argument("--no-compress", action="store_true", help="ZIP ohne Kompression (schneller)")
    p_bak.add_argument("--exclude-preset", choices=["smart", "full", "custom"], default="smart")
    p_bak.add_argument("--exclude", action="append", default=[], help="Zusaetzliches Ausschlussmuster")
    p_bak.add_argument("--project", action="append", default=[], help="Nur bestimmte Projekte (Name oder ID, mehrfach moeglich)")
    p_bak.add_argument("--chat", action="append", default=[], help="Nur bestimmte Chats (Titel oder ID, mehrfach moeglich)")
    p_bak.add_argument("--no-project-files", action="store_true", help="Nur Projekt-Config & Chats, ohne Code-Dateien")
    p_bak.add_argument("--no-subagents", action="store_true", help="Subagent-Unterchats nicht automatisch einschliessen")
    p_bak.add_argument("--no-standalone-chats", action="store_true")
    p_bak.add_argument("--no-config", action="store_true")
    p_bak.add_argument("--no-plugins", action="store_true")
    p_bak.add_argument("--no-extras", action="store_true")
    p_bak.add_argument("--only-projects-and-chats", action="store_true")
    p_bak.add_argument("--note", default="", help="Optionale Notiz im Manifest")
    p_bak.add_argument("--json", action="store_true")
    p_bak.set_defaults(func=_cmd_backup)

    # inspect
    p_ins = sub.add_parser("inspect", help="Untersucht ein bestehendes Backup und vergleicht mit lokalem Stand")
    p_ins.add_argument("backup_path", help="Pfad zur .agbackup.zip Datei oder zum Backup-Ordner")
    p_ins.add_argument("--json", action="store_true")
    p_ins.set_defaults(func=_cmd_inspect)

    # restore
    p_res = sub.add_parser("restore", help="Stellt ausgewaehlte Projekte, Chats, Plugins & Config wieder her")
    p_res.add_argument("backup_path", help="Pfad zur .agbackup.zip Datei oder zum Backup-Ordner")
    p_res.add_argument("--project", action="append", default=[], help="Nur bestimmte Projekte wiederherstellen")
    p_res.add_argument("--chat", action="append", default=[], help="Nur bestimmte Chats wiederherstellen")
    p_res.add_argument("--remap", action="append", default=[], help="Zielpfad umleiten: ProjektName=/neuer/pfad")
    p_res.add_argument("--no-project-config", action="store_true")
    p_res.add_argument("--no-project-files", action="store_true")
    p_res.add_argument("--no-subagents", action="store_true")
    p_res.add_argument("--no-standalone-chats", action="store_true")
    p_res.add_argument("--no-config", action="store_true")
    p_res.add_argument("--no-plugins", action="store_true")
    p_res.add_argument("--no-extras", action="store_true")
    p_res.add_argument("--include-config", action="store_true", help="Bei --project/--chat auch globale Config einschliessen")
    p_res.add_argument("--include-plugins", action="store_true", help="Bei --project/--chat auch Plugins einschliessen")
    p_res.add_argument("--include-extras", action="store_true", help="Bei --project/--chat auch Extras einschliessen")
    p_res.add_argument("--conflict", choices=["overwrite", "skip"], default="overwrite")
    p_res.add_argument("--no-safety-snapshot", action="store_true")
    p_res.add_argument("--dry-run", action="store_true", help="Nur Vorschau anzeigen, nichts aendern")
    p_res.add_argument("--json", action="store_true")
    p_res.set_defaults(func=_cmd_restore)

    # verify
    p_ver = sub.add_parser("verify", help="Prueft SHA-256 Pruefsummen und SQLite-Integritaet eines Backups")
    p_ver.add_argument("backup_path")
    p_ver.add_argument("--skip-sqlite", action="store_true")
    p_ver.add_argument("--json", action="store_true")
    p_ver.set_defaults(func=_cmd_verify)

    # export-chat
    p_exp = sub.add_parser("export-chat", help="Exportiert einen Chat-Verlauf als lesbares Markdown")
    p_exp.add_argument("chat_id", help="Conversation UUID")
    p_exp.add_argument("--backup", default=None, help="Optional aus Backup statt lokal lesen")
    p_exp.add_argument("-o", "--output", default=None, help="Ausgabedatei (.md)")
    p_exp.add_argument("--max-messages", type=int, default=500)
    p_exp.set_defaults(func=_cmd_export_chat)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        # Default to launching Web GUI!
        args = parser.parse_args(["gui"])
    return int(args.func(args))
