"""Selective restore engine with dry-run, safety snapshots, SQLite/protobuf merge, and path remapping."""

from __future__ import annotations

import datetime
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .backup import sqlite_safe_backup
from .paths import (
    AntigravityPaths,
    build_uri_replacements,
    detect_antigravity_running,
    format_bytes,
    path_to_uri,
    suggest_remapped_path,
    uri_to_path,
)
from .protobuf_wire import (
    encode_agyhub_summaries_pb,
    parse_agyhub_summaries_pb,
    rewrite_uris_in_protobuf,
)
from .scanner import extract_transcript_preview
from .verify import BackupReader


ProgressCallback = Callable[[Dict[str, Any]], None]


DEFAULT_SUMMARIES_SCHEMA_SQL = [
    """CREATE TABLE IF NOT EXISTS `conversation_summaries` (
        `conversation_id` text,
        `title` text NOT NULL DEFAULT "",
        `preview` text NOT NULL DEFAULT "",
        `step_count` integer NOT NULL DEFAULT 0,
        `last_modified_time` datetime NOT NULL,
        `workspace_uris` text NOT NULL,
        `status` text NOT NULL DEFAULT "",
        `source` text NOT NULL DEFAULT "",
        `project_id` text NOT NULL DEFAULT "",
        `agent_name` text NOT NULL DEFAULT "",
        `parent_conversation_id` text NOT NULL DEFAULT "",
        `nesting_depth` integer NOT NULL DEFAULT 0,
        `battle_id` text NOT NULL DEFAULT "",
        `winning_conversation_id` text NOT NULL DEFAULT "",
        `not_fully_idle` numeric NOT NULL DEFAULT false,
        `killed` numeric NOT NULL DEFAULT false,
        `last_user_input_time` datetime NOT NULL,
        `last_user_input_step_index` integer NOT NULL DEFAULT -1,
        `app_data_dir` text NOT NULL DEFAULT "",
        `raw_summary` blob,
        `group_id` text NOT NULL DEFAULT "",
        PRIMARY KEY (`conversation_id`)
    )""",
    "CREATE INDEX IF NOT EXISTS `idx_conversation_summaries_last_user_input_time` ON `conversation_summaries`(`last_user_input_time`)",
    "CREATE INDEX IF NOT EXISTS `idx_conversation_summaries_last_modified_time` ON `conversation_summaries`(`last_modified_time`)",
    "CREATE TABLE IF NOT EXISTS search_schema_version (version INTEGER PRIMARY KEY)",
    """CREATE VIRTUAL TABLE IF NOT EXISTS conversations_fts USING fts5(
        conversation_id UNINDEXED,
        chunk_index UNINDEXED,
        chunk_first_step UNINDEXED,
        chunk_last_step UNINDEXED,
        last_modified_time UNINDEXED,
        step_count UNINDEXED,
        last_step_created_at UNINDEXED,
        archived UNINDEXED,
        user_step_byte_offsets UNINDEXED,
        agent_step_byte_offsets UNINDEXED,
        title,
        workspace,
        project,
        user_body,
        agent_body,
        tokenize = 'unicode61 remove_diacritics 2',
        prefix = '1 2 3'
    )""",
    "CREATE TABLE IF NOT EXISTS conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL) WITHOUT ROWID",
]


def _safe_join(base: Path, rel_posix: str) -> Path:
    """Safely join a POSIX relative archive path under `base`, preventing path traversal."""
    clean_parts = [p for p in rel_posix.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in clean_parts):
        raise ValueError(f"Unsicherer Archivpfad abgelehnt: {rel_posix}")
    base_res = base.resolve()
    target = (base_res / Path(*clean_parts)).resolve() if clean_parts else base_res
    try:
        target.relative_to(base_res)
    except ValueError as exc:
        raise ValueError(f"Pfad außerhalb des Zielordners abgelehnt: {rel_posix}") from exc
    return target


def _atomic_write_bytes(dst: Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".agbtmp")
    tmp.write_bytes(data)
    os.replace(tmp, dst)


def _atomic_extract(reader: BackupReader, arc_path: str, dst: Path) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".agbtmp")
    try:
        written = reader.extract_to(arc_path, tmp)
        os.replace(tmp, dst)
        return written
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def _apply_replacements(text: str, replacements: Sequence[Tuple[str, str]]) -> str:
    if not text or not replacements:
        return text
    out = text
    for old, new in replacements:
        if old in out:
            out = out.replace(old, new)
    return out


def list_backups_in_dir(backup_dir: str | Path) -> List[Dict[str, Any]]:
    """List valid Antigravity backups (ZIP files and folders) in `backup_dir`."""
    root = Path(backup_dir).expanduser()
    if not root.exists() or not root.is_dir():
        return []

    found: List[Dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
        is_candidate = False
        if entry.is_file() and entry.name.lower().endswith(".zip"):
            is_candidate = True
        elif entry.is_dir() and (entry / "manifest.json").is_file():
            is_candidate = True
        if not is_candidate:
            continue

        try:
            with BackupReader(entry) as reader:
                manifest = reader.read_manifest()
            if entry.is_file():
                sz = entry.stat().st_size
            else:
                sz = sum(
                    os.path.getsize(os.path.join(r, f))
                    for r, _, fs in os.walk(entry)
                    for f in fs
                )
            stats = manifest.get("stats") or {}
            found.append(
                {
                    "name": entry.name,
                    "path": str(entry.resolve()),
                    "format": "zip" if entry.is_file() else "folder",
                    "size_bytes": sz,
                    "size_human": format_bytes(sz),
                    "created_at": manifest.get("created_at", ""),
                    "note": manifest.get("note", ""),
                    "source_os": (manifest.get("source_host") or {}).get("os", ""),
                    "project_count": stats.get("project_count", len(manifest.get("projects", []))),
                    "chat_count": stats.get("chat_count", len(manifest.get("chats", {}))),
                    "top_level_chat_count": stats.get("top_level_chat_count", 0),
                    "plugin_count": stats.get("plugin_count", len(manifest.get("plugins", []))),
                    "file_count": stats.get("file_count", 0),
                }
            )
        except Exception:
            continue

    found.sort(key=lambda b: b.get("created_at", ""), reverse=True)
    return found


def _read_local_chat_timestamps(paths: AntigravityPaths) -> Dict[str, str]:
    """Read local `conversation_id -> last_modified_time` map for conflict status."""
    result: Dict[str, str] = {}
    if paths.conversations_dir.exists():
        for f in paths.conversations_dir.iterdir():
            if f.is_file() and f.suffix in (".db", ".pb") and not f.name.endswith((".db-wal", ".db-shm")):
                result[f.stem] = ""
    if paths.summaries_db.exists():
        try:
            conn = sqlite3.connect(str(paths.summaries_db), timeout=5.0)
            conn.execute("PRAGMA query_only = ON")
            for cid, lmt in conn.execute(
                "SELECT conversation_id, last_modified_time FROM conversation_summaries"
            ):
                result[str(cid)] = str(lmt or "")
            conn.close()
        except sqlite3.Error:
            pass
    return result


def inspect_backup(
    backup_path: str | Path,
    target_paths: AntigravityPaths,
) -> Dict[str, Any]:
    """Inspect a backup archive/folder and annotate every item with local conflict status."""
    with BackupReader(backup_path) as reader:
        manifest = reader.read_manifest()

    local_chats = _read_local_chat_timestamps(target_paths)
    source_host = manifest.get("source_host") or {}
    orig_home = str(source_host.get("home_dir") or "")
    all_chats = manifest.get("chats") or {}

    def _enrich_chat(cid: str) -> Dict[str, Any]:
        c = dict(all_chats.get(cid) or {"id": cid, "title": cid[:8]})
        c["exists_locally"] = cid in local_chats
        c["local_last_modified_time"] = local_chats.get(cid, "")
        desc_ids = [d for d in c.get("descendant_ids", []) if d in all_chats]
        c["children"] = [
            {
                "id": did,
                "title": all_chats[did].get("title", did[:8]),
                "agent_name": all_chats[did].get("agent_name", ""),
                "step_count": all_chats[did].get("step_count", 0),
                "size_bytes": all_chats[did].get("size_bytes", 0),
                "exists_locally": did in local_chats,
            }
            for did in desc_ids
        ]
        c["subtree_size_bytes"] = int(c.get("size_bytes", 0)) + sum(
            int(all_chats[d].get("size_bytes", 0)) for d in desc_ids
        )
        return c

    projects_view: List[Dict[str, Any]] = []
    for proj in manifest.get("projects") or []:
        pid = proj["id"]
        cfg_exists = (target_paths.projects_dir / f"{pid}.json").exists()
        resources_view = []
        for res in proj.get("resources") or []:
            orig_path = str(res.get("original_path") or "")
            suggested = suggest_remapped_path(orig_path, orig_home)
            target_exists = bool(suggested and Path(suggested).exists())
            resources_view.append(
                {
                    **res,
                    "suggested_target_path": suggested,
                    "target_exists_locally": target_exists,
                }
            )
        p_chats = [_enrich_chat(cid) for cid in (proj.get("chat_ids") or []) if cid in all_chats]
        p_chats.sort(key=lambda c: c.get("last_modified_time", ""), reverse=True)
        projects_view.append(
            {
                **proj,
                "config_exists_locally": cfg_exists,
                "resources": resources_view,
                "chats": p_chats,
                "chat_count": len(p_chats),
                "subagent_chat_count": sum(len(c["children"]) for c in p_chats),
                "workspace_size_bytes": sum(int(r.get("size_bytes", 0)) for r in resources_view),
                "chats_size_bytes": sum(int(c.get("subtree_size_bytes", 0)) for c in p_chats),
            }
        )

    standalone_view = [
        _enrich_chat(cid)
        for cid in (manifest.get("standalone_chat_ids") or [])
        if cid in all_chats
    ]
    standalone_view.sort(key=lambda c: c.get("last_modified_time", ""), reverse=True)

    global_labels = {
        "config_json": ("Einstellungen & Theme (config.json)", target_paths.config_json.exists()),
        "mcp_config": ("MCP-Server Konfiguration (mcp_config.json)", target_paths.mcp_config_json.exists()),
        "antigravity_state": ("App-Status (antigravity_state.pbtxt)", target_paths.state_pbtxt.exists()),
        "global_rules_skills": ("Globale Rules, Skills & Hooks", target_paths.config_dir.exists()),
        "sidecars": ("Sidecars & Sidecar-Daten", target_paths.sidecar_data_dir.exists()),
    }
    global_view = [
        {
            "id": gid,
            "label": global_labels.get(gid, (gid, False))[0],
            "exists_locally": global_labels.get(gid, (gid, False))[1],
        }
        for gid in (manifest.get("global_config") or [])
    ]

    plugins_view = []
    for pl in manifest.get("plugins") or []:
        pl_id = pl["id"]
        exists_loc = (
            (target_paths.plugins_config_dir / pl_id).exists()
            or (target_paths.plugin_data_dir / pl_id).exists()
        )
        plugins_view.append({**pl, "exists_locally": exists_loc})

    extra_labels = {
        "scratch": ("Scratch-Ordner", target_paths.scratch_dir.exists()),
        "tempmedia": ("Temp Media Storage", target_paths.tempmedia_dir.exists()),
        "app_ui_state": (
            "UI-Layout, Pins & Artefakt-Kommentare",
            bool(target_paths.app_storage_json and target_paths.app_storage_json.exists()),
        ),
    }
    extras_view = [
        {
            "id": eid,
            "label": extra_labels.get(eid, (eid, False))[0],
            "exists_locally": extra_labels.get(eid, (eid, False))[1],
        }
        for eid in (manifest.get("extras") or [])
    ]

    proc_status = detect_antigravity_running(target_paths)

    return {
        "backup_path": str(Path(backup_path).expanduser().resolve()),
        "manifest_version": manifest.get("manifest_version"),
        "tool_version": manifest.get("tool_version"),
        "created_at": manifest.get("created_at"),
        "note": manifest.get("note", ""),
        "format": manifest.get("format", "zip"),
        "exclude_preset": manifest.get("exclude_preset", ""),
        "source_host": source_host,
        "target_host": {
            "home_dir": str(Path.home()),
            "gemini_dir": str(target_paths.gemini_dir),
            "antigravity_running": proc_status["running"],
            "antigravity_processes": proc_status["processes"],
        },
        "stats": manifest.get("stats") or {},
        "projects": projects_view,
        "standalone_chats": standalone_view,
        "global_config": global_view,
        "plugins": plugins_view,
        "extras": extras_view,
    }


def read_backup_chat_preview(
    backup_path: str | Path,
    cid: str,
    max_messages: int = 80,
) -> Dict[str, Any]:
    """Read transcript preview and artifacts for a chat directly from inside a backup."""
    with BackupReader(backup_path) as reader:
        manifest = reader.read_manifest()
        c_meta = (manifest.get("chats") or {}).get(cid) or {}
        messages: List[Dict[str, Any]] = []
        t_arc = f"conversations/{cid}/brain/.system_generated/logs/transcript.jsonl"
        if reader.exists(t_arc):
            text = reader.read_bytes(t_arc).decode("utf-8", errors="replace")
            messages = extract_transcript_preview(text, max_messages=max_messages)
    return {
        "conversation_id": cid,
        "title": c_meta.get("title", cid[:8]),
        "artifacts": c_meta.get("artifacts", []),
        "messages": messages,
    }


def build_default_restore_selection(inspection: Dict[str, Any]) -> Dict[str, Any]:
    """Build a selection object that restores everything in an inspected backup."""
    proj_sel: Dict[str, Any] = {}
    for p in inspection.get("projects", []):
        remaps: Dict[str, str] = {}
        for r in p.get("resources", []):
            remaps[str(r["index"])] = r.get("suggested_target_path") or r.get("original_path") or ""
        proj_sel[p["id"]] = {
            "restore_config": bool(p.get("config_included")),
            "restore_files": bool(p.get("files_included")),
            "chat_ids": [c["id"] for c in p.get("chats", [])],
            "include_subagents": True,
            "target_paths": remaps,
        }
    return {
        "projects": proj_sel,
        "standalone_chat_ids": [c["id"] for c in inspection.get("standalone_chats", [])],
        "include_subagents": True,
        "global_config_ids": [g["id"] for g in inspection.get("global_config", [])],
        "plugin_ids": [pl["id"] for pl in inspection.get("plugins", [])],
        "extra_ids": [e["id"] for e in inspection.get("extras", [])],
    }


def _create_safety_snapshot(
    paths: AntigravityPaths,
    project_ids_to_touch: Iterable[str],
) -> Path:
    """Snapshot critical metadata files before any restore modifies them."""
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    snap_dir = paths.gemini_dir / "antigravity-restore-safety" / f"safety_{ts}"
    snap_dir.mkdir(parents=True, exist_ok=True)

    if paths.summaries_db.exists():
        try:
            sqlite_safe_backup(paths.summaries_db, snap_dir / "conversation_summaries.db")
        except Exception:
            shutil.copy2(paths.summaries_db, snap_dir / "conversation_summaries.db")

    for src, rel in [
        (paths.agyhub_summaries_pb, "agyhub_summaries_proto.pb"),
        (paths.state_pbtxt, "antigravity_state.pbtxt"),
        (paths.config_json, "config/config.json"),
        (paths.mcp_config_json, "config/mcp_config.json"),
    ]:
        if src.exists():
            dst = snap_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    if paths.app_storage_json and paths.app_storage_json.exists():
        shutil.copy2(paths.app_storage_json, snap_dir / "app_storage.json")

    for pid in project_ids_to_touch:
        pf = paths.projects_dir / f"{pid}.json"
        if pf.exists():
            dst = snap_dir / "config" / "projects" / pf.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(pf, dst)

    return snap_dir


def _merge_summaries_and_proto(
    reader: BackupReader,
    target_paths: AntigravityPaths,
    chat_ids_to_restore: Set[str],
    conflict_mode: str,
    replacements: Sequence[Tuple[str, str]],
) -> Dict[str, Any]:
    """Merge selected rows from backup's `summaries_subset.db` into target DB and `agyhub_summaries_proto.pb`."""
    stats = {"summaries_merged": 0, "summaries_skipped": 0, "fts_merged": 0, "proto_updated": 0}
    if not chat_ids_to_restore or not reader.exists("conversations/summaries_subset.db"):
        return stats

    with tempfile.TemporaryDirectory(prefix="agb_merge_") as tmp:
        sub_db_path = Path(tmp) / "summaries_subset.db"
        reader.extract_to("conversations/summaries_subset.db", sub_db_path)

        target_paths.antigravity_dir.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(str(sub_db_path))
        dst = sqlite3.connect(str(target_paths.summaries_db), timeout=15.0)
        try:
            src_cur = src.cursor()
            dst_cur = dst.cursor()

            # Ensure target schema exists (handles fresh Antigravity install!)
            existing_dst_tables = {
                r[0]
                for r in dst_cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "conversation_summaries" not in existing_dst_tables:
                for stmt in DEFAULT_SUMMARIES_SCHEMA_SQL:
                    dst_cur.execute(stmt)
                dst_cur.execute("INSERT OR IGNORE INTO search_schema_version (version) VALUES (4)")

            src_tables = {
                r[0]
                for r in src_cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            dst_tables = {
                r[0]
                for r in dst_cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }

            existing_cids: Set[str] = set()
            if "conversation_summaries" in dst_tables:
                existing_cids = {
                    str(r[0])
                    for r in dst_cur.execute("SELECT conversation_id FROM conversation_summaries")
                }

            proto_updates: Dict[str, bytes] = {}
            actually_merged_cids: Set[str] = set()

            if "conversation_summaries" in src_tables and "conversation_summaries" in dst_tables:
                src_cols = [r[1] for r in src_cur.execute("PRAGMA table_info(conversation_summaries)")]
                dst_cols = [r[1] for r in dst_cur.execute("PRAGMA table_info(conversation_summaries)")]
                common_cols = [c for c in src_cols if c in dst_cols]
                col_idx = {c: i for i, c in enumerate(common_cols)}
                col_sql = ", ".join(f'"{c}"' for c in common_cols)
                ph_sql = ", ".join("?" for _ in common_cols)

                for cid in sorted(chat_ids_to_restore):
                    if conflict_mode == "skip" and cid in existing_cids:
                        stats["summaries_skipped"] += 1
                        continue
                    row = src_cur.execute(
                        f"SELECT {col_sql} FROM conversation_summaries WHERE conversation_id = ?",
                        (cid,),
                    ).fetchone()
                    if not row:
                        continue
                    vals = list(row)
                    if replacements:
                        if "workspace_uris" in col_idx and isinstance(vals[col_idx["workspace_uris"]], str):
                            vals[col_idx["workspace_uris"]] = _apply_replacements(
                                vals[col_idx["workspace_uris"]], replacements
                            )
                        if "raw_summary" in col_idx and isinstance(vals[col_idx["raw_summary"]], (bytes, bytearray)):
                            vals[col_idx["raw_summary"]] = rewrite_uris_in_protobuf(
                                bytes(vals[col_idx["raw_summary"]]), replacements
                            )

                    dst_cur.execute(
                        f"INSERT OR REPLACE INTO conversation_summaries ({col_sql}) VALUES ({ph_sql})",
                        vals,
                    )
                    stats["summaries_merged"] += 1
                    actually_merged_cids.add(cid)

                    if "raw_summary" in col_idx and isinstance(vals[col_idx["raw_summary"]], (bytes, bytearray)):
                        proto_updates[cid] = bytes(vals[col_idx["raw_summary"]])

            # Merge FTS5 search index rows for actually restored conversations
            if (
                actually_merged_cids
                and "conversations_fts" in src_tables
                and "conversations_fts" in dst_tables
            ):
                src_fts_cols = [r[1] for r in src_cur.execute("PRAGMA table_info(conversations_fts)")]
                dst_fts_cols = [r[1] for r in dst_cur.execute("PRAGMA table_info(conversations_fts)")]
                common_fts = [c for c in src_fts_cols if c in dst_fts_cols]
                fts_idx = {c: i for i, c in enumerate(common_fts)}
                fts_col_sql = ", ".join(f'"{c}"' for c in common_fts)
                fts_ph_sql = ", ".join("?" for _ in common_fts)

                for cid in sorted(actually_merged_cids):
                    dst_cur.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (cid,))
                    fts_rows = src_cur.execute(
                        f"SELECT {fts_col_sql} FROM conversations_fts WHERE conversation_id = ?",
                        (cid,),
                    ).fetchall()
                    for frow in fts_rows:
                        fvals = list(frow)
                        if replacements and "workspace" in fts_idx and isinstance(fvals[fts_idx["workspace"]], str):
                            fvals[fts_idx["workspace"]] = _apply_replacements(
                                fvals[fts_idx["workspace"]], replacements
                            )
                        dst_cur.execute(
                            f"INSERT INTO conversations_fts ({fts_col_sql}) VALUES ({fts_ph_sql})",
                            fvals,
                        )
                        stats["fts_merged"] += 1

            # Merge conversation_parents
            if (
                actually_merged_cids
                and "conversation_parents" in src_tables
                and "conversation_parents" in dst_tables
            ):
                for cid in sorted(actually_merged_cids):
                    prow = src_cur.execute(
                        "SELECT conversation_id, parent_id FROM conversation_parents WHERE conversation_id = ?",
                        (cid,),
                    ).fetchone()
                    if prow:
                        dst_cur.execute(
                            "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                            prow,
                        )

            dst.commit()
            try:
                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        finally:
            src.close()
            dst.close()

        # Merge into agyhub_summaries_proto.pb so Hub UI sees restored chats immediately
        if proto_updates:
            existing_entries: Dict[str, bytes] = {}
            other_fields = []
            if target_paths.agyhub_summaries_pb.exists():
                try:
                    existing_entries, other_fields = parse_agyhub_summaries_pb(
                        target_paths.agyhub_summaries_pb.read_bytes()
                    )
                except Exception:
                    existing_entries, other_fields = {}, []

            for cid, raw in proto_updates.items():
                if conflict_mode == "skip" and cid in existing_entries:
                    continue
                existing_entries[cid] = raw
                stats["proto_updated"] += 1

            encoded = encode_agyhub_summaries_pb(existing_entries, other_fields)
            _atomic_write_bytes(target_paths.agyhub_summaries_pb, encoded)

    return stats


def _merge_app_storage_ui(
    reader: BackupReader,
    target_paths: AntigravityPaths,
    restored_project_ids: Set[str],
    restored_chat_ids: Set[str],
    restore_full_ui_extra: bool,
    conflict_mode: str,
) -> bool:
    """Safely merge UI pins, project order, artifact comments, and safe preferences into app_storage.json."""
    if not target_paths.app_storage_json or not reader.exists("extras/app_ui_state.json"):
        return False

    try:
        payload = json.loads(reader.read_bytes("extras/app_ui_state.json").decode("utf-8"))
    except Exception:
        return False

    src_keys = payload.get("keys") or {}
    if not isinstance(src_keys, dict) or not src_keys:
        return False

    orig_brain_dir = str(payload.get("original_brain_dir") or "")
    target_brain_dir = str(target_paths.brain_dir)
    brain_repls = build_uri_replacements(orig_brain_dir, target_brain_dir)

    dst_data: Dict[str, Any] = {}
    if target_paths.app_storage_json.exists():
        try:
            loaded = json.loads(target_paths.app_storage_json.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                dst_data = loaded
        except Exception:
            dst_data = {}

    changed = False

    def _merge_json_list_key(key: str, allowed_ids: Optional[Set[str]]) -> None:
        nonlocal changed
        if key not in src_keys:
            return
        try:
            src_list = json.loads(src_keys[key]) if isinstance(src_keys[key], str) else src_keys[key]
        except Exception:
            return
        if not isinstance(src_list, list):
            return
        cur_list: List[Any] = []
        if key in dst_data:
            try:
                parsed = json.loads(dst_data[key]) if isinstance(dst_data[key], str) else dst_data[key]
                if isinstance(parsed, list):
                    cur_list = parsed
            except Exception:
                cur_list = []

        added = False
        for item in src_list:
            if allowed_ids is not None and str(item) not in allowed_ids:
                continue
            if item not in cur_list:
                cur_list.append(item)
                added = True
        if added:
            dst_data[key] = json.dumps(cur_list, ensure_ascii=False)
            changed = True

    if restored_project_ids or restore_full_ui_extra:
        _merge_json_list_key("projectsOrder", None if restore_full_ui_extra else restored_project_ids)
        _merge_json_list_key("pinnedProjectIds", None if restore_full_ui_extra else restored_project_ids)

    if restored_chat_ids or restore_full_ui_extra:
        _merge_json_list_key(
            "pinned_conversations_order",
            None if restore_full_ui_extra else restored_chat_ids,
        )

    # Merge artifact comments belonging to restored chats (with brain URI remapping!)
    if "comments" in src_keys and (restored_chat_ids or restore_full_ui_extra):
        try:
            src_comments = (
                json.loads(src_keys["comments"])
                if isinstance(src_keys["comments"], str)
                else src_keys["comments"]
            )
            dst_comments = (
                json.loads(dst_data["comments"])
                if isinstance(dst_data.get("comments"), str)
                else (dst_data.get("comments") if isinstance(dst_data.get("comments"), dict) else {})
            )
            if isinstance(src_comments, dict):
                dst_comments.setdefault("files", {})
                dst_comments.setdefault("artifacts", {})
                src_arts = src_comments.get("artifacts") or {}
                if isinstance(src_arts, dict):
                    art_changed = False
                    for uri, val in src_arts.items():
                        matches_chat = restore_full_ui_extra or any(cid in uri for cid in restored_chat_ids)
                        if not matches_chat:
                            continue
                        new_uri = _apply_replacements(uri, brain_repls)
                        if conflict_mode == "skip" and new_uri in dst_comments["artifacts"]:
                            continue
                        dst_comments["artifacts"][new_uri] = val
                        art_changed = True
                    if art_changed:
                        dst_data["comments"] = json.dumps(dst_comments, ensure_ascii=False)
                        changed = True
        except Exception:
            pass

    if restore_full_ui_extra:
        simple_ui_keys = [
            "projectsGroupBy",
            "projectsFolderSortBy",
            "theme-preset-dark",
            "sidebar_collapsed_sections",
            "sidebar_collapsed_section_headers",
            "auxPaneWidth",
            "hubSurfaceBackgroundColor",
            "jetski.seasonalTouches.enabled",
        ]
        for k in simple_ui_keys:
            if k not in src_keys:
                continue
            if conflict_mode == "skip" and k in dst_data:
                continue
            dst_data[k] = src_keys[k]
            changed = True

    if changed:
        _atomic_write_bytes(
            target_paths.app_storage_json,
            json.dumps(dst_data, ensure_ascii=False, indent=2).encode("utf-8"),
        )
    return changed


def _merge_plugin_registry_entries(
    reader: BackupReader,
    target_paths: AntigravityPaths,
    restored_plugin_ids: Set[str],
) -> None:
    """When restoring plugins without full config.json, register missing plugins in target config.json."""
    if not restored_plugin_ids or not reader.exists("global_config/config.json"):
        return
    try:
        src_cfg = json.loads(reader.read_bytes("global_config/config.json").decode("utf-8"))
        src_plugins = src_cfg.get("plugins") or {}
    except Exception:
        return
    if not isinstance(src_plugins, dict):
        return

    dst_cfg: Dict[str, Any] = {}
    if target_paths.config_json.exists():
        try:
            dst_cfg = json.loads(target_paths.config_json.read_text(encoding="utf-8"))
        except Exception:
            return
    if not isinstance(dst_cfg, dict):
        return

    dst_plugins = dst_cfg.setdefault("plugins", {})
    changed = False
    for pl_id in restored_plugin_ids:
        if pl_id in src_plugins and pl_id not in dst_plugins:
            dst_plugins[pl_id] = src_plugins[pl_id]
            changed = True
    if changed:
        _atomic_write_bytes(
            target_paths.config_json,
            json.dumps(dst_cfg, ensure_ascii=False, indent=2).encode("utf-8"),
        )


def restore_backup(
    backup_path: str | Path,
    target_paths: AntigravityPaths,
    selection: Optional[Dict[str, Any]] = None,
    conflict_mode: str = "overwrite",
    create_safety_snapshot: bool = True,
    dry_run: bool = False,
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """Selectively restore projects, chats, configs, plugins, and extras from a backup.

    `selection` structure:
    ```json
    {
      "projects": {
        "<project_id>": {
          "restore_config": true,
          "restore_files": true,
          "chat_ids": ["<cid>", ...],
          "include_subagents": true,
          "target_paths": {"0": "D:\\NewPath\\MyProject"}
        }
      },
      "standalone_chat_ids": ["<cid>", ...],
      "explicit_chat_ids": ["<cid>", ...],
      "include_subagents": true,
      "global_config_ids": ["config_json", ...],
      "plugin_ids": ["dark-souls-theme", ...],
      "extra_ids": ["scratch", ...]
    }
    ```
    """
    if conflict_mode not in ("overwrite", "skip"):
        raise ValueError(f"Ungültiger conflict_mode: {conflict_mode}")

    def emit(phase: str, message: str, current: int = 0, total: int = 0) -> None:
        if progress_cb:
            progress_cb(
                {
                    "phase": phase,
                    "message": message,
                    "current": current,
                    "total": total,
                }
            )

    inspection = inspect_backup(backup_path, target_paths)
    if selection is None:
        selection = build_default_restore_selection(inspection)

    with BackupReader(backup_path) as reader:
        manifest = reader.read_manifest()
        source_host = manifest.get("source_host") or {}
        orig_home = str(source_host.get("home_dir") or "")
        manifest_projects = {p["id"]: p for p in manifest.get("projects") or []}
        manifest_chats = manifest.get("chats") or {}

        sel_projects = selection.get("projects") or {}
        inc_sub_global = bool(selection.get("include_subagents", True))

        # Collect selected chats + descendants
        selected_chat_ids: Set[str] = set()

        def _add_chat(cid: str, with_sub: bool) -> None:
            if cid not in manifest_chats:
                return
            selected_chat_ids.add(cid)
            if with_sub:
                for did in manifest_chats[cid].get("descendant_ids") or []:
                    if did in manifest_chats:
                        selected_chat_ids.add(did)

        for pid, psel in sel_projects.items():
            if not isinstance(psel, dict):
                continue
            inc_sub = bool(psel.get("include_subagents", inc_sub_global))
            for cid in psel.get("chat_ids") or []:
                _add_chat(str(cid), inc_sub)

        for cid in selection.get("standalone_chat_ids") or []:
            _add_chat(str(cid), inc_sub_global)

        for cid in selection.get("explicit_chat_ids") or []:
            _add_chat(str(cid), False)

        selected_global_ids = set(selection.get("global_config_ids") or [])
        selected_plugin_ids = set(selection.get("plugin_ids") or [])
        selected_extra_ids = set(selection.get("extra_ids") or [])

        # Collect path remappings across all selected projects
        all_replacements: List[Tuple[str, str]] = []
        project_target_maps: Dict[str, Dict[int, str]] = {}
        remapped_summary: List[Dict[str, str]] = []

        for pid, psel in sel_projects.items():
            if pid not in manifest_projects or not isinstance(psel, dict):
                continue
            proj = manifest_projects[pid]
            tpaths = psel.get("target_paths") or {}
            if isinstance(tpaths, str):
                tpaths = {"0": tpaths}
            rmap: Dict[int, str] = {}
            for res in proj.get("resources") or []:
                idx = int(res.get("index", 0))
                orig_p = str(res.get("original_path") or "")
                chosen = str(tpaths.get(str(idx)) or tpaths.get(idx) or "").strip()
                if not chosen:
                    chosen = suggest_remapped_path(orig_p, orig_home)
                rmap[idx] = chosen
                if orig_p and chosen and orig_p.rstrip("/\\") != chosen.rstrip("/\\"):
                    all_replacements.extend(build_uri_replacements(orig_p, chosen))
                    remapped_summary.append(
                        {
                            "project_id": pid,
                            "project_name": proj["name"],
                            "from": orig_p,
                            "to": chosen,
                        }
                    )
            project_target_maps[pid] = rmap

        # Deduplicate replacements (longest first)
        dedup_repls: List[Tuple[str, str]] = []
        seen_r = set()
        for pair in sorted(all_replacements, key=lambda kv: len(kv[0]), reverse=True):
            if pair not in seen_r:
                seen_r.add(pair)
                dedup_repls.append(pair)

        # Compute total steps
        total_steps = (
            len(sel_projects)
            + len(selected_chat_ids)
            + len(selected_global_ids)
            + len(selected_plugin_ids)
            + len(selected_extra_ids)
            + 3
        )
        step = 0

        report: Dict[str, Any] = {
            "dry_run": dry_run,
            "conflict_mode": conflict_mode,
            "backup_path": str(Path(backup_path).expanduser().resolve()),
            "safety_snapshot_path": "",
            "antigravity_running": detect_antigravity_running(target_paths)["running"],
            "remapped_paths": remapped_summary,
            "projects_restored": [],
            "projects_skipped": [],
            "project_files_written": 0,
            "project_files_skipped": 0,
            "chats_restored": [],
            "chats_skipped": [],
            "summaries_merge": {},
            "global_config_restored": [],
            "global_config_skipped": [],
            "plugins_restored": [],
            "plugins_skipped": [],
            "extras_restored": [],
            "extras_skipped": [],
            "warnings": [],
        }

        # Pre-restore safety snapshot
        if create_safety_snapshot and not dry_run:
            emit("safety", "Erstelle Sicherheits-Snapshot vor Wiederherstellung...", 0, total_steps)
            snap_dir = _create_safety_snapshot(target_paths, sel_projects.keys())
            report["safety_snapshot_path"] = str(snap_dir)

        restored_project_ids: Set[str] = set()
        restored_chat_ids: Set[str] = set()
        restored_plugin_ids: Set[str] = set()

        # 1. Restore Projects (config JSON + workspace files)
        for pid, psel in sel_projects.items():
            step += 1
            if pid not in manifest_projects or not isinstance(psel, dict):
                continue
            proj = manifest_projects[pid]
            restore_cfg = bool(psel.get("restore_config", False)) and bool(proj.get("config_included"))
            restore_files = bool(psel.get("restore_files", False)) and bool(proj.get("files_included"))
            emit("projects", f"Stelle Projekt wieder her: {proj['name']}", step, total_steps)

            rmap = project_target_maps.get(pid, {})
            proj_did_something = False

            # 1a. Project config JSON
            if restore_cfg and proj.get("config_archive_path") and reader.exists(proj["config_archive_path"]):
                dst_cfg = target_paths.projects_dir / f"{pid}.json"
                if conflict_mode == "skip" and dst_cfg.exists():
                    report["projects_skipped"].append({"id": pid, "name": proj["name"], "reason": "config_exists"})
                else:
                    if not dry_run:
                        raw_cfg = reader.read_bytes(proj["config_archive_path"]).decode("utf-8")
                        try:
                            cfg_obj = json.loads(raw_cfg)
                            res_list = (cfg_obj.get("projectResources") or {}).get("resources")
                            if isinstance(res_list, list):
                                for idx, r_obj in enumerate(res_list):
                                    if isinstance(r_obj, dict) and idx in rmap and rmap[idx]:
                                        r_obj["folderUri"] = path_to_uri(rmap[idx], encode_colon=True)
                            raw_out = json.dumps(cfg_obj, ensure_ascii=False, indent=2).encode("utf-8")
                        except Exception:
                            raw_out = _apply_replacements(raw_cfg, dedup_repls).encode("utf-8")
                        _atomic_write_bytes(dst_cfg, raw_out)
                    proj_did_something = True
                    restored_project_ids.add(pid)

            # 1b. Project workspace files
            if restore_files:
                for res in proj.get("resources") or []:
                    if not res.get("files_included"):
                        continue
                    idx = int(res.get("index", 0))
                    dst_root_str = rmap.get(idx) or res.get("original_path") or ""
                    if not dst_root_str:
                        report["warnings"].append(f"Kein Zielpfad für Projekt {proj['name']} Ressource {idx}")
                        continue
                    dst_root = Path(dst_root_str).expanduser()
                    prefix = str(res.get("archive_prefix") or f"projects/{pid}/resources/{idx}").rstrip("/")
                    arc_files = reader.list_prefix(prefix)
                    for arc_f in arc_files:
                        rel = arc_f[len(prefix) + 1 :]
                        dst_f = _safe_join(dst_root, rel)
                        if conflict_mode == "skip" and dst_f.exists():
                            report["project_files_skipped"] += 1
                            continue
                        if not dry_run:
                            _atomic_extract(reader, arc_f, dst_f)
                        report["project_files_written"] += 1
                    proj_did_something = True
                    restored_project_ids.add(pid)

            if proj_did_something:
                report["projects_restored"].append(
                    {
                        "id": pid,
                        "name": proj["name"],
                        "config": restore_cfg,
                        "files": restore_files,
                        "target_paths": rmap,
                    }
                )

        # 2. Restore Conversations (DB, legacy .pb, annotation, brain)
        for cid in sorted(selected_chat_ids):
            step += 1
            c_meta = manifest_chats.get(cid) or {}
            title = c_meta.get("title") or cid[:8]
            emit("chats", f"Stelle Chat wieder her: {title}", step, total_steps)

            dst_db = target_paths.conversations_dir / f"{cid}.db"
            dst_pb = target_paths.conversations_dir / f"{cid}.pb"
            dst_ann = target_paths.annotations_dir / f"{cid}.pbtxt"
            dst_brain = target_paths.brain_dir / cid

            already_exists = dst_db.exists() or dst_pb.exists()
            if conflict_mode == "skip" and already_exists:
                report["chats_skipped"].append({"id": cid, "title": title})
                continue

            if not dry_run:
                # Conversation SQLite DB
                arc_db = f"conversations/{cid}/conversation.db"
                if reader.exists(arc_db):
                    # CRITICAL: Remove stale WAL/SHM before overwriting DB!
                    for suffix in ("-wal", "-shm"):
                        stale = Path(str(dst_db) + suffix)
                        if stale.exists():
                            try:
                                stale.unlink()
                            except OSError as exc:
                                report["warnings"].append(f"Konnte {stale.name} nicht löschen: {exc}")
                    _atomic_extract(reader, arc_db, dst_db)

                # Legacy .pb file
                arc_pb = f"conversations/{cid}/legacy.pb"
                if reader.exists(arc_pb):
                    _atomic_extract(reader, arc_pb, dst_pb)

                # Annotation .pbtxt
                arc_ann = f"conversations/{cid}/annotation.pbtxt"
                if reader.exists(arc_ann):
                    _atomic_extract(reader, arc_ann, dst_ann)

                # Brain directory
                brain_prefix = f"conversations/{cid}/brain"
                brain_files = reader.list_prefix(brain_prefix)
                if brain_files:
                    if conflict_mode == "overwrite" and dst_brain.exists():
                        shutil.rmtree(dst_brain, ignore_errors=True)
                    dst_brain.mkdir(parents=True, exist_ok=True)
                    for bf in brain_files:
                        rel = bf[len(brain_prefix) + 1 :]
                        dst_bf = _safe_join(dst_brain, rel)
                        _atomic_extract(reader, bf, dst_bf)

            restored_chat_ids.add(cid)
            report["chats_restored"].append({"id": cid, "title": title})

        # 2b. Merge conversation_summaries.db + conversations_fts + agyhub_summaries_proto.pb
        if restored_chat_ids:
            emit("summaries", "Aktualisiere Chat-Datenbank, Suchindex & Hub-Cache...", step, total_steps)
            if not dry_run:
                report["summaries_merge"] = _merge_summaries_and_proto(
                    reader=reader,
                    target_paths=target_paths,
                    chat_ids_to_restore=restored_chat_ids,
                    conflict_mode=conflict_mode,
                    replacements=dedup_repls,
                )
            else:
                report["summaries_merge"] = {
                    "summaries_merged": len(restored_chat_ids),
                    "proto_updated": len(restored_chat_ids),
                }

        # Helper for directory restore
        def _restore_tree(arc_prefix: str, dst_dir: Path) -> int:
            files = reader.list_prefix(arc_prefix)
            written = 0
            for af in files:
                rel = af[len(arc_prefix) + 1 :]
                dst_f = _safe_join(dst_dir, rel)
                if conflict_mode == "skip" and dst_f.exists():
                    continue
                if not dry_run:
                    _atomic_extract(reader, af, dst_f)
                written += 1
            return written

        # 3. Restore Global Config
        single_cfg_map = {
            "config_json": ("global_config/config.json", target_paths.config_json),
            "mcp_config": ("global_config/mcp_config.json", target_paths.mcp_config_json),
            "antigravity_state": ("global_config/antigravity_state.pbtxt", target_paths.state_pbtxt),
        }
        for gid, (arc_p, dst_p) in single_cfg_map.items():
            if gid not in selected_global_ids:
                continue
            step += 1
            if not reader.exists(arc_p):
                continue
            emit("config", f"Stelle Konfiguration wieder her: {gid}", step, total_steps)
            if conflict_mode == "skip" and dst_p.exists():
                report["global_config_skipped"].append(gid)
                continue
            if not dry_run:
                _atomic_extract(reader, arc_p, dst_p)
            report["global_config_restored"].append(gid)

        if "global_rules_skills" in selected_global_ids:
            step += 1
            emit("config", "Stelle globale Rules, Skills & Hooks wieder her...", step, total_steps)
            if _restore_tree("global_config/rules_skills", target_paths.config_dir) > 0:
                report["global_config_restored"].append("global_rules_skills")
            else:
                report["global_config_skipped"].append("global_rules_skills")

        if "sidecars" in selected_global_ids:
            step += 1
            emit("config", "Stelle Sidecars wieder her...", step, total_steps)
            w1 = _restore_tree("global_config/sidecars_config", target_paths.sidecars_config_dir)
            w2 = _restore_tree("global_config/sidecar_data", target_paths.sidecar_data_dir)
            if w1 + w2 > 0:
                report["global_config_restored"].append("sidecars")
            else:
                report["global_config_skipped"].append("sidecars")

        # 4. Restore Plugins & Themes
        if selected_plugin_ids and reader.exists("plugins/remote_plugin_sync_state.json"):
            if conflict_mode == "overwrite" or not target_paths.remote_plugin_sync_state.exists():
                if not dry_run:
                    _atomic_extract(
                        reader,
                        "plugins/remote_plugin_sync_state.json",
                        target_paths.remote_plugin_sync_state,
                    )

        for pname in sorted(selected_plugin_ids):
            step += 1
            emit("plugins", f"Stelle Plugin wieder her: {pname}", step, total_steps)
            cfg_dst = target_paths.plugins_config_dir / pname
            dat_dst = target_paths.plugin_data_dir / pname
            sec_dst = target_paths.secplugins_dir / pname

            if conflict_mode == "skip" and (cfg_dst.exists() or dat_dst.exists()):
                report["plugins_skipped"].append(pname)
                continue

            if not dry_run and conflict_mode == "overwrite":
                for d, pref in [
                    (cfg_dst, f"plugins/{pname}/config"),
                    (dat_dst, f"plugins/{pname}/data"),
                    (sec_dst, f"plugins/{pname}/secplugin"),
                ]:
                    if d.exists() and reader.list_prefix(pref):
                        shutil.rmtree(d, ignore_errors=True)

            w_cfg = _restore_tree(f"plugins/{pname}/config", cfg_dst)
            w_dat = _restore_tree(f"plugins/{pname}/data", dat_dst)
            w_sec = _restore_tree(f"plugins/{pname}/secplugin", sec_dst)
            if w_cfg + w_dat + w_sec > 0:
                restored_plugin_ids.add(pname)
                report["plugins_restored"].append(pname)
            else:
                report["plugins_skipped"].append(pname)

        # Register restored plugins in config.json if config_json wasn't overwritten
        if restored_plugin_ids and "config_json" not in report["global_config_restored"] and not dry_run:
            _merge_plugin_registry_entries(reader, target_paths, restored_plugin_ids)

        # 5. Restore Extras
        if "scratch" in selected_extra_ids:
            step += 1
            emit("extras", "Stelle Scratch-Ordner wieder her...", step, total_steps)
            if _restore_tree("extras/scratch", target_paths.scratch_dir) > 0:
                report["extras_restored"].append("scratch")
            else:
                report["extras_skipped"].append("scratch")

        if "tempmedia" in selected_extra_ids:
            step += 1
            emit("extras", "Stelle Temp Media Storage wieder her...", step, total_steps)
            if _restore_tree("extras/tempmedia", target_paths.tempmedia_dir) > 0:
                report["extras_restored"].append("tempmedia")
            else:
                report["extras_skipped"].append("tempmedia")

        restore_full_ui = "app_ui_state" in selected_extra_ids
        if restore_full_ui or restored_project_ids or restored_chat_ids:
            step += 1
            emit("extras", "Aktualisiere sichere UI-Metadaten (Pins, Reihenfolge, Kommentare)...", step, total_steps)
            if not dry_run:
                merged_ui = _merge_app_storage_ui(
                    reader=reader,
                    target_paths=target_paths,
                    restored_project_ids=restored_project_ids,
                    restored_chat_ids=restored_chat_ids,
                    restore_full_ui_extra=restore_full_ui,
                    conflict_mode=conflict_mode,
                )
                if restore_full_ui and merged_ui:
                    report["extras_restored"].append("app_ui_state")
            elif restore_full_ui:
                report["extras_restored"].append("app_ui_state")

    emit("done", "Vorschau erstellt." if dry_run else "Wiederherstellung erfolgreich abgeschlossen!", total_steps, total_steps)
    return report
