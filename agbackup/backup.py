"""Selective backup engine supporting portable .agbackup.zip and folder backups."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import MANIFEST_VERSION, __version__
from .exclude import resolve_exclude_patterns, walk_filtered_files
from .paths import AntigravityPaths, format_bytes
from .scanner import GLOBAL_RULE_SKILL_ENTRIES, _read_safe_app_storage, scan_installation


ProgressCallback = Callable[[Dict[str, Any]], None]


def sqlite_safe_backup(src_db: Path, dst_db: Path) -> None:
    """Create an atomic, WAL-safe standalone SQLite copy of `src_db` at `dst_db`."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    if dst_db.exists():
        dst_db.unlink()

    try:
        src_conn = sqlite3.connect(str(src_db), timeout=10.0)
        try:
            dst_conn = sqlite3.connect(str(dst_db))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        return
    except sqlite3.Error:
        # Fallback: stage .db + -wal + -shm in a temp dir and backup from there
        with tempfile.TemporaryDirectory(prefix="agb_sql_") as tmp:
            tmp_dir = Path(tmp)
            staged = tmp_dir / src_db.name
            shutil.copy2(src_db, staged)
            for suffix in ("-wal", "-shm"):
                side = Path(str(src_db) + suffix)
                if side.exists():
                    shutil.copy2(side, Path(str(staged) + suffix))
            src_conn = sqlite3.connect(str(staged), timeout=10.0)
            try:
                dst_conn = sqlite3.connect(str(dst_db))
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()


def _create_summaries_subset_db(
    src_summaries_db: Path,
    dst_db: Path,
    selected_chat_ids: Set[str],
) -> Dict[str, int]:
    """Export only selected conversations' rows from `conversation_summaries.db`."""
    counts = {"summaries": 0, "fts": 0, "parents": 0}
    if not src_summaries_db.exists() or not selected_chat_ids:
        return counts

    with tempfile.TemporaryDirectory(prefix="agb_sum_") as tmp:
        staged = Path(tmp) / "source_summaries.db"
        sqlite_safe_backup(src_summaries_db, staged)

        src = sqlite3.connect(str(staged))
        dst = sqlite3.connect(str(dst_db))
        try:
            src_cur = src.cursor()
            dst_cur = dst.cursor()

            # Recreate exact schema from source DB
            schema_rows = src_cur.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                "AND name NOT LIKE 'conversations_fts_%'"
            ).fetchall()

            # Tables first, then indexes
            for typ, name, sql in schema_rows:
                if typ == "table":
                    dst_cur.execute(sql)
            for typ, name, sql in schema_rows:
                if typ == "index":
                    dst_cur.execute(sql)

            id_list = sorted(selected_chat_ids)
            chunk_size = 200

            existing_tables = {
                r[0]
                for r in src_cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }

            if "search_schema_version" in existing_tables:
                for row in src_cur.execute("SELECT * FROM search_schema_version"):
                    placeholders = ",".join("?" for _ in row)
                    dst_cur.execute(
                        f"INSERT OR REPLACE INTO search_schema_version VALUES ({placeholders})",
                        row,
                    )

            if "conversation_summaries" in existing_tables:
                cols = [
                    r[1]
                    for r in src_cur.execute("PRAGMA table_info(conversation_summaries)")
                ]
                col_list = ", ".join(f'"{c}"' for c in cols)
                ph = ", ".join("?" for _ in cols)
                for i in range(0, len(id_list), chunk_size):
                    batch = id_list[i : i + chunk_size]
                    in_ph = ",".join("?" for _ in batch)
                    rows = src_cur.execute(
                        f"SELECT {col_list} FROM conversation_summaries "
                        f"WHERE conversation_id IN ({in_ph})",
                        batch,
                    ).fetchall()
                    if rows:
                        dst_cur.executemany(
                            f"INSERT OR REPLACE INTO conversation_summaries ({col_list}) VALUES ({ph})",
                            rows,
                        )
                        counts["summaries"] += len(rows)

            if "conversations_fts" in existing_tables:
                cols = [
                    r[1]
                    for r in src_cur.execute("PRAGMA table_info(conversations_fts)")
                ]
                col_list = ", ".join(f'"{c}"' for c in cols)
                ph = ", ".join("?" for _ in cols)
                for i in range(0, len(id_list), chunk_size):
                    batch = id_list[i : i + chunk_size]
                    in_ph = ",".join("?" for _ in batch)
                    rows = src_cur.execute(
                        f"SELECT {col_list} FROM conversations_fts "
                        f"WHERE conversation_id IN ({in_ph})",
                        batch,
                    ).fetchall()
                    if rows:
                        dst_cur.executemany(
                            f"INSERT INTO conversations_fts ({col_list}) VALUES ({ph})",
                            rows,
                        )
                        counts["fts"] += len(rows)

            if "conversation_parents" in existing_tables:
                for i in range(0, len(id_list), chunk_size):
                    batch = id_list[i : i + chunk_size]
                    in_ph = ",".join("?" for _ in batch)
                    rows = src_cur.execute(
                        f"SELECT conversation_id, parent_id FROM conversation_parents "
                        f"WHERE conversation_id IN ({in_ph})",
                        batch,
                    ).fetchall()
                    if rows:
                        dst_cur.executemany(
                            "INSERT OR REPLACE INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)",
                            rows,
                        )
                        counts["parents"] += len(rows)

            dst.commit()
        finally:
            src.close()
            dst.close()

    return counts


class _ArchiveWriter:
    """Unified writer for both `.agbackup.zip` (ZIP64) and uncompressed folder backups."""

    def __init__(
        self,
        output_path: Path,
        fmt: str = "zip",
        compress: bool = True,
    ) -> None:
        self.output_path = output_path
        self.fmt = fmt
        self.compress = compress
        self.files_manifest: Dict[str, Dict[str, Any]] = {}
        self.total_bytes_written = 0
        self._zf: Optional[zipfile.ZipFile] = None
        self._temp_zip_path: Optional[Path] = None

    def __enter__(self) -> "_ArchiveWriter":
        if self.fmt == "zip":
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            self._temp_zip_path = self.output_path.with_suffix(self.output_path.suffix + ".tmp")
            comp = zipfile.ZIP_DEFLATED if self.compress else zipfile.ZIP_STORED
            self._zf = zipfile.ZipFile(
                self._temp_zip_path,
                mode="w",
                compression=comp,
                allowZip64=True,
                compresslevel=6 if self.compress else None,
            )
        else:
            self.output_path.mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._zf is not None:
            self._zf.close()
            self._zf = None
            if exc_type is None and self._temp_zip_path and self._temp_zip_path.exists():
                os.replace(self._temp_zip_path, self.output_path)
            elif self._temp_zip_path and self._temp_zip_path.exists():
                try:
                    self._temp_zip_path.unlink()
                except OSError:
                    pass

    def write_bytes(self, arc_path: str, data: bytes, record_hash: bool = True) -> int:
        arc_norm = arc_path.replace("\\", "/").lstrip("/")
        digest = hashlib.sha256(data).hexdigest() if record_hash else ""
        size = len(data)
        if self.fmt == "zip":
            assert self._zf is not None
            self._zf.writestr(arc_norm, data)
        else:
            dst = self.output_path / Path(*arc_norm.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
        if record_hash:
            self.files_manifest[arc_norm] = {"sha256": digest, "size": size}
        self.total_bytes_written += size
        return size

    def write_file(self, arc_path: str, src_path: Path) -> int:
        arc_norm = arc_path.replace("\\", "/").lstrip("/")
        h = hashlib.sha256()
        size = 0
        if self.fmt == "zip":
            assert self._zf is not None
            zi = zipfile.ZipInfo.from_file(src_path, arcname=arc_norm)
            zi.compress_type = zipfile.ZIP_DEFLATED if self.compress else zipfile.ZIP_STORED
            with src_path.open("rb") as rf, self._zf.open(zi, "w") as wf:
                while True:
                    chunk = rf.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
                    wf.write(chunk)
                    size += len(chunk)
        else:
            dst = self.output_path / Path(*arc_norm.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            with src_path.open("rb") as rf, dst.open("wb") as wf:
                while True:
                    chunk = rf.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
                    wf.write(chunk)
                    size += len(chunk)
            try:
                shutil.copystat(src_path, dst)
            except OSError:
                pass
        self.files_manifest[arc_norm] = {"sha256": h.hexdigest(), "size": size}
        self.total_bytes_written += size
        return size


def _is_inside(candidate: Path, parent: Path) -> bool:
    """Return True if `candidate` equals or lies inside `parent`."""
    try:
        candidate.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def build_default_selection(scan_data: Dict[str, Any]) -> Dict[str, Any]:
    """Create a full default selection object selecting everything scanned."""
    projects_sel: Dict[str, Any] = {}
    for p in scan_data.get("projects", []):
        chat_ids = [c["id"] for c in p.get("chats", [])]
        projects_sel[p["id"]] = {
            "include_config": bool(p.get("has_config", True)),
            "include_files": bool(p.get("resources")),
            "chat_ids": chat_ids,
            "include_subagents": True,
        }
    return {
        "projects": projects_sel,
        "standalone_chat_ids": [c["id"] for c in scan_data.get("standalone_chats", [])],
        "include_subagents": True,
        "global_config_ids": [g["id"] for g in scan_data.get("global_config", [])],
        "plugin_ids": [pl["id"] for pl in scan_data.get("plugins", [])],
        "extra_ids": [e["id"] for e in scan_data.get("extras", [])],
    }


def create_backup(
    paths: AntigravityPaths,
    output_path: Path,
    selection: Optional[Dict[str, Any]] = None,
    fmt: str = "zip",
    compress: bool = True,
    exclude_preset: str = "smart",
    custom_excludes: Sequence[str] = (),
    note: str = "",
    progress_cb: Optional[ProgressCallback] = None,
) -> Dict[str, Any]:
    """Create a selective Antigravity backup archive or directory.

    `selection` structure:
    ```json
    {
      "projects": {
        "<project_id>": {
          "include_config": true,
          "include_files": true,
          "chat_ids": ["<cid1>", ...],
          "include_subagents": true
        }
      },
      "standalone_chat_ids": ["<cid>", ...],
      "explicit_chat_ids": ["<cid>", ...],
      "include_subagents": true,
      "global_config_ids": ["config_json", "mcp_config", ...],
      "plugin_ids": ["dark-souls-theme", ...],
      "extra_ids": ["scratch", "tempmedia", "app_ui_state"]
    }
    ```
    """
    def emit(phase: str, message: str, current: int = 0, total: int = 0, bytes_done: int = 0) -> None:
        if progress_cb:
            progress_cb(
                {
                    "phase": phase,
                    "message": message,
                    "current": current,
                    "total": total,
                    "bytes_done": bytes_done,
                }
            )

    emit("scan", "Scanning Antigravity installation...")
    scan_data = scan_installation(
        paths, exclude_preset=exclude_preset, custom_excludes=custom_excludes
    )
    if selection is None:
        selection = build_default_selection(scan_data)

    exclude_patterns = resolve_exclude_patterns(exclude_preset, custom_excludes)
    projects_by_id = {p["id"]: p for p in scan_data["projects"]}
    all_chats_index = scan_data["all_chats_index"]
    top_chats_by_id: Dict[str, Dict[str, Any]] = {}
    for p in scan_data["projects"]:
        for c in p["chats"]:
            top_chats_by_id[c["id"]] = c
    for c in scan_data["standalone_chats"]:
        top_chats_by_id[c["id"]] = c

    # Resolve all selected chat IDs (including automatic subagent descendants)
    sel_projects = selection.get("projects") or {}
    include_subagents_global = bool(selection.get("include_subagents", True))

    selected_chat_ids: Set[str] = set()
    selected_top_chat_ids: Set[str] = set()

    def _add_chat_with_option(cid: str, with_subagents: bool) -> None:
        if cid not in all_chats_index:
            return
        selected_chat_ids.add(cid)
        if cid in top_chats_by_id:
            selected_top_chat_ids.add(cid)
        if with_subagents:
            for did in all_chats_index[cid].get("descendant_ids", []):
                selected_chat_ids.add(did)

    for pid, psel in sel_projects.items():
        if not isinstance(psel, dict):
            continue
        inc_sub = bool(psel.get("include_subagents", include_subagents_global))
        for cid in psel.get("chat_ids") or []:
            _add_chat_with_option(str(cid), inc_sub)

    for cid in selection.get("standalone_chat_ids") or []:
        _add_chat_with_option(str(cid), include_subagents_global)

    for cid in selection.get("explicit_chat_ids") or []:
        _add_chat_with_option(str(cid), False)

    selected_global_ids = set(selection.get("global_config_ids") or [])
    selected_plugin_ids = set(selection.get("plugin_ids") or [])
    selected_extra_ids = set(selection.get("extra_ids") or [])

    # Normalize output path extension for zip mode
    out_path = Path(output_path).expanduser().resolve()
    if fmt == "zip" and not out_path.name.lower().endswith(".zip"):
        out_path = Path(str(out_path) + ".agbackup.zip")

    # Estimate total work units for progress bar
    total_steps = (
        len(sel_projects)
        + len(selected_chat_ids)
        + len(selected_global_ids)
        + len(selected_plugin_ids)
        + len(selected_extra_ids)
        + 3
    )
    step_num = 0
    warnings: List[str] = []

    manifest_projects: List[Dict[str, Any]] = []
    manifest_chats: Dict[str, Dict[str, Any]] = {}
    manifest_global: List[str] = []
    manifest_plugins: List[Dict[str, Any]] = []
    manifest_extras: List[str] = []

    with _ArchiveWriter(out_path, fmt=fmt, compress=compress) as writer:
        # 1. Projects (config + workspace files)
        for pid, psel in sel_projects.items():
            step_num += 1
            if pid not in projects_by_id or not isinstance(psel, dict):
                continue
            proj = projects_by_id[pid]
            inc_cfg = bool(psel.get("include_config", False))
            inc_files = bool(psel.get("include_files", False))
            proj_selected_chats = [
                c["id"]
                for c in proj["chats"]
                if c["id"] in selected_chat_ids
            ]
            if not inc_cfg and not inc_files and not proj_selected_chats:
                continue

            emit("projects", f"Backing up project: {proj['name']}", step_num, total_steps, writer.total_bytes_written)

            config_arc = ""
            if inc_cfg and proj.get("config_file"):
                pf = paths.projects_dir / proj["config_file"]
                if pf.exists():
                    config_arc = f"projects/{pid}/project.json"
                    writer.write_file(config_arc, pf)

            backed_resources: List[Dict[str, Any]] = []
            for res in proj.get("resources", []):
                r_idx = res["index"]
                local_path = res["local_path"]
                res_entry = {
                    "index": r_idx,
                    "folder_uri": res["folder_uri"],
                    "original_path": local_path,
                    "files_included": False,
                    "file_count": 0,
                    "size_bytes": 0,
                    "archive_prefix": f"projects/{pid}/resources/{r_idx}",
                }
                if inc_files and local_path and res["exists"]:
                    root_p = Path(local_path)
                    files = walk_filtered_files(root_p, exclude_patterns)
                    r_count = 0
                    r_bytes = 0
                    for abs_f, rel_posix, _ in files:
                        # Avoid backing up the output archive into itself!
                        if _is_inside(abs_f, out_path) or abs_f.resolve() == out_path:
                            continue
                        if writer._temp_zip_path and abs_f.resolve() == writer._temp_zip_path.resolve():
                            continue
                        arc = f"projects/{pid}/resources/{r_idx}/{rel_posix}"
                        try:
                            r_bytes += writer.write_file(arc, abs_f)
                            r_count += 1
                        except OSError as exc:
                            warnings.append(f"Skipped file ({abs_f}): {exc}")
                    res_entry["files_included"] = True
                    res_entry["file_count"] = r_count
                    res_entry["size_bytes"] = r_bytes
                backed_resources.append(res_entry)

            manifest_projects.append(
                {
                    "id": pid,
                    "name": proj["name"],
                    "is_sidecar": proj["is_sidecar"],
                    "sidecar_id": proj["sidecar_id"],
                    "pinned": proj["pinned"],
                    "config_included": bool(config_arc),
                    "config_archive_path": config_arc,
                    "files_included": any(r["files_included"] for r in backed_resources),
                    "resources": backed_resources,
                    "chat_ids": proj_selected_chats,
                }
            )

        # 2. Conversations (summaries subset + per-chat DB, brain, annotation)
        with tempfile.TemporaryDirectory(prefix="agb_stage_") as stage_tmp:
            stage_dir = Path(stage_tmp)

            # 2a. Summaries subset DB
            summaries_counts = {"summaries": 0, "fts": 0, "parents": 0}
            has_summaries_subset = False
            if selected_chat_ids and paths.summaries_db.exists():
                emit("summaries", "Building SQLite summary index for selected chats...", step_num, total_steps, writer.total_bytes_written)
                sub_db = stage_dir / "summaries_subset.db"
                try:
                    summaries_counts = _create_summaries_subset_db(
                        paths.summaries_db, sub_db, selected_chat_ids
                    )
                    if sub_db.exists():
                        writer.write_file("conversations/summaries_subset.db", sub_db)
                        has_summaries_subset = True
                except Exception as exc:
                    warnings.append(f"Failed to export conversation_summaries.db subset: {exc}")

            # 2b. Per-chat files
            for cid in sorted(selected_chat_ids):
                step_num += 1
                c_meta = all_chats_index.get(cid, {})
                top_meta = top_chats_by_id.get(cid)
                title = c_meta.get("title") or cid[:8]
                emit("chats", f"Backing up chat: {title}", step_num, total_steps, writer.total_bytes_written)

                has_db = False
                has_legacy_pb = False
                has_annotation = False
                brain_files = 0
                chat_bytes = 0

                # SQLite conversation DB (atomic WAL-safe online backup!)
                src_db = paths.conversations_dir / f"{cid}.db"
                if src_db.exists():
                    staged_db = stage_dir / f"{cid}.db"
                    try:
                        sqlite_safe_backup(src_db, staged_db)
                        chat_bytes += writer.write_file(f"conversations/{cid}/conversation.db", staged_db)
                        has_db = True
                    except Exception as exc:
                        warnings.append(f"Chat DB error ({cid}): {exc}")
                    finally:
                        if staged_db.exists():
                            try:
                                staged_db.unlink()
                            except OSError:
                                pass

                # Legacy .pb file (universal backwards compatibility)
                src_pb = paths.conversations_dir / f"{cid}.pb"
                if src_pb.exists():
                    try:
                        chat_bytes += writer.write_file(f"conversations/{cid}/legacy.pb", src_pb)
                        has_legacy_pb = True
                    except OSError as exc:
                        warnings.append(f"Legacy chat file error ({cid}): {exc}")

                # Annotation .pbtxt
                src_ann = paths.annotations_dir / f"{cid}.pbtxt"
                if src_ann.exists():
                    try:
                        chat_bytes += writer.write_file(f"conversations/{cid}/annotation.pbtxt", src_ann)
                        has_annotation = True
                    except OSError as exc:
                        warnings.append(f"Annotation error ({cid}): {exc}")

                # Brain directory (artifacts, transcripts, scratch, uploads)
                src_brain = paths.brain_dir / cid
                if src_brain.exists() and src_brain.is_dir():
                    for root, _, files in os.walk(src_brain):
                        for fn in sorted(files):
                            abs_f = Path(root) / fn
                            rel = abs_f.relative_to(src_brain).as_posix()
                            try:
                                chat_bytes += writer.write_file(f"conversations/{cid}/brain/{rel}", abs_f)
                                brain_files += 1
                            except OSError as exc:
                                warnings.append(f"Skipped brain file ({abs_f}): {exc}")

                manifest_chats[cid] = {
                    "id": cid,
                    "title": title,
                    "preview": (top_meta or {}).get("preview", ""),
                    "project_id": c_meta.get("project_id", "outside-of-project"),
                    "parent_conversation_id": c_meta.get("parent_conversation_id", ""),
                    "agent_name": c_meta.get("agent_name", ""),
                    "step_count": c_meta.get("step_count", 0),
                    "last_modified_time": c_meta.get("last_modified_time", ""),
                    "pinned": bool((top_meta or {}).get("pinned", False)),
                    "archived": bool((top_meta or {}).get("archived", False)),
                    "starred": bool((top_meta or {}).get("starred", False)),
                    "workspace_uris": (top_meta or {}).get("workspace_uris", []),
                    "artifacts": (top_meta or {}).get("artifacts", []),
                    "has_db": has_db,
                    "has_legacy_pb": has_legacy_pb,
                    "has_annotation": has_annotation,
                    "has_transcript": bool((top_meta or {}).get("has_transcript", False)),
                    "brain_file_count": brain_files,
                    "size_bytes": chat_bytes,
                    "descendant_ids": [
                        d for d in c_meta.get("descendant_ids", []) if d in selected_chat_ids
                    ],
                }

        # 3. Global Configuration & Customizations
        def _write_dir_tree(src_root: Path, arc_prefix: str) -> int:
            written = 0
            if not src_root.exists():
                return 0
            if src_root.is_file():
                writer.write_file(arc_prefix, src_root)
                return 1
            for root, _, files in os.walk(src_root):
                for fn in sorted(files):
                    abs_f = Path(root) / fn
                    if _is_inside(abs_f, out_path) or abs_f.resolve() == out_path:
                        continue
                    if writer._temp_zip_path and abs_f.resolve() == writer._temp_zip_path.resolve():
                        continue
                    rel = abs_f.relative_to(src_root).as_posix()
                    try:
                        writer.write_file(f"{arc_prefix}/{rel}", abs_f)
                        written += 1
                    except OSError as exc:
                        warnings.append(f"Skipped file ({abs_f}): {exc}")
            return written

        if "config_json" in selected_global_ids and paths.config_json.exists():
            step_num += 1
            emit("config", "Backing up config.json...", step_num, total_steps, writer.total_bytes_written)
            writer.write_file("global_config/config.json", paths.config_json)
            manifest_global.append("config_json")

        if "mcp_config" in selected_global_ids and paths.mcp_config_json.exists():
            step_num += 1
            emit("config", "Backing up mcp_config.json...", step_num, total_steps, writer.total_bytes_written)
            writer.write_file("global_config/mcp_config.json", paths.mcp_config_json)
            manifest_global.append("mcp_config")

        if "antigravity_state" in selected_global_ids and paths.state_pbtxt.exists():
            step_num += 1
            emit("config", "Backing up antigravity_state.pbtxt...", step_num, total_steps, writer.total_bytes_written)
            writer.write_file("global_config/antigravity_state.pbtxt", paths.state_pbtxt)
            manifest_global.append("antigravity_state")

        if "global_rules_skills" in selected_global_ids:
            step_num += 1
            emit("config", "Backing up global rules, skills & hooks...", step_num, total_steps, writer.total_bytes_written)
            count = 0
            for entry_name in GLOBAL_RULE_SKILL_ENTRIES:
                p = paths.config_dir / entry_name
                if p.exists():
                    count += _write_dir_tree(p, f"global_config/rules_skills/{entry_name}")
            if count > 0:
                manifest_global.append("global_rules_skills")

        if "sidecars" in selected_global_ids:
            step_num += 1
            emit("config", "Backing up sidecars...", step_num, total_steps, writer.total_bytes_written)
            c1 = _write_dir_tree(paths.sidecars_config_dir, "global_config/sidecars_config")
            c2 = _write_dir_tree(paths.sidecar_data_dir, "global_config/sidecar_data")
            if c1 + c2 > 0:
                manifest_global.append("sidecars")

        # 4. Plugins & Themes
        plugins_scan_map = {pl["id"]: pl for pl in scan_data["plugins"]}
        if selected_plugin_ids and paths.remote_plugin_sync_state.exists():
            writer.write_file("plugins/remote_plugin_sync_state.json", paths.remote_plugin_sync_state)

        for pname in sorted(selected_plugin_ids):
            step_num += 1
            emit("plugins", f"Backing up plugin: {pname}", step_num, total_steps, writer.total_bytes_written)
            c_cfg = _write_dir_tree(paths.plugins_config_dir / pname, f"plugins/{pname}/config")
            c_dat = _write_dir_tree(paths.plugin_data_dir / pname, f"plugins/{pname}/data")
            c_sec = _write_dir_tree(paths.secplugins_dir / pname, f"plugins/{pname}/secplugin")
            if c_cfg + c_dat + c_sec > 0:
                pinfo = plugins_scan_map.get(pname, {})
                manifest_plugins.append(
                    {
                        "id": pname,
                        "name": pinfo.get("name", pname),
                        "version": pinfo.get("version", ""),
                        "description": pinfo.get("description", ""),
                        "has_config": c_cfg > 0,
                        "has_data": c_dat > 0,
                        "has_secplugin": c_sec > 0,
                        "file_count": c_cfg + c_dat + c_sec,
                    }
                )

        # 5. Extras
        if "scratch" in selected_extra_ids and paths.scratch_dir.exists():
            step_num += 1
            emit("extras", "Backing up scratch directory...", step_num, total_steps, writer.total_bytes_written)
            if _write_dir_tree(paths.scratch_dir, "extras/scratch") > 0:
                manifest_extras.append("scratch")

        if "tempmedia" in selected_extra_ids and paths.tempmedia_dir.exists():
            step_num += 1
            emit("extras", "Backing up temp media storage...", step_num, total_steps, writer.total_bytes_written)
            if _write_dir_tree(paths.tempmedia_dir, "extras/tempmedia") > 0:
                manifest_extras.append("tempmedia")

        # Always capture filtered app_ui_state when app_ui_state extra OR chats/projects are backed up
        safe_app_storage = _read_safe_app_storage(paths)
        if safe_app_storage and ("app_ui_state" in selected_extra_ids or manifest_projects or manifest_chats):
            step_num += 1
            emit("extras", "Backing up safe UI metadata...", step_num, total_steps, writer.total_bytes_written)
            ui_payload = {
                "full_ui_state_selected": "app_ui_state" in selected_extra_ids,
                "original_brain_dir": str(paths.brain_dir),
                "keys": safe_app_storage,
            }
            writer.write_bytes(
                "extras/app_ui_state.json",
                json.dumps(ui_payload, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            if "app_ui_state" in selected_extra_ids:
                manifest_extras.append("app_ui_state")

        # 6. Write Manifest (must be last so it holds every file's SHA-256!)
        standalone_backed = [
            cid
            for cid, cm in manifest_chats.items()
            if (not cm["parent_conversation_id"] or cm["parent_conversation_id"] not in manifest_chats)
            and (
                cm["project_id"] in ("", "outside-of-project")
                or cm["project_id"] not in {p["id"] for p in manifest_projects}
            )
        ]

        manifest = {
            "manifest_version": MANIFEST_VERSION,
            "tool_version": __version__,
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "note": note,
            "format": fmt,
            "compressed": compress if fmt == "zip" else False,
            "exclude_preset": exclude_preset,
            "exclude_patterns": exclude_patterns,
            "source_host": {
                "os": platform.system(),
                "platform": platform.platform(),
                "home_dir": str(Path.home()),
                "gemini_dir": str(paths.gemini_dir),
                "antigravity_dir": str(paths.antigravity_dir),
                "brain_dir": str(paths.brain_dir),
            },
            "has_summaries_subset": has_summaries_subset,
            "summaries_counts": summaries_counts,
            "projects": manifest_projects,
            "standalone_chat_ids": standalone_backed,
            "chats": manifest_chats,
            "global_config": manifest_global,
            "plugins": manifest_plugins,
            "extras": manifest_extras,
            "stats": {
                "project_count": len(manifest_projects),
                "chat_count": len(manifest_chats),
                "top_level_chat_count": len(
                    [
                        cid
                        for cid, c in manifest_chats.items()
                        if not c["parent_conversation_id"]
                        or c["parent_conversation_id"] not in manifest_chats
                    ]
                ),
                "plugin_count": len(manifest_plugins),
                "file_count": len(writer.files_manifest),
                "uncompressed_bytes": writer.total_bytes_written,
            },
            "warnings": warnings,
            "files": writer.files_manifest,
        }
        emit("manifest", "Writing manifest & SHA-256 checksums...", total_steps, total_steps, writer.total_bytes_written)
        writer.write_bytes(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
            record_hash=False,
        )

    final_size = (
        out_path.stat().st_size
        if out_path.is_file()
        else sum(
            os.path.getsize(os.path.join(r, f))
            for r, _, fs in os.walk(out_path)
            for f in fs
        )
    )
    emit("done", f"Backup completed: {out_path.name} ({format_bytes(final_size)})", total_steps, total_steps, final_size)

    return {
        "output_path": str(out_path),
        "format": fmt,
        "archive_size_bytes": final_size,
        "archive_size_human": format_bytes(final_size),
        "stats": manifest["stats"],
        "warnings": warnings,
        "created_at": manifest["created_at"],
    }
