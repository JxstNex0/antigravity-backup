"""Scans a local Antigravity installation for projects, chats, configs, plugins, and extras."""

from __future__ import annotations

import json
import os
import platform
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .exclude import (
    SAFE_APP_STORAGE_KEYS,
    resolve_exclude_patterns,
    walk_filtered_files,
)
from .paths import (
    AntigravityPaths,
    detect_antigravity_running,
    format_bytes,
    uri_to_path,
)


GLOBAL_RULE_SKILL_ENTRIES = [
    "GEMINI.md",
    "AGENTS.md",
    "hooks.json",
    "rules.json",
    "skills.json",
    "plugins.json",
    "rules",
    "skills",
    "workflows",
    "agents",
]


def _dir_stats(path: Path) -> Tuple[int, int]:
    """Return `(file_count, total_bytes)` recursively for a directory."""
    if not path.exists():
        return 0, 0
    if path.is_file():
        try:
            return 1, path.stat().st_size
        except OSError:
            return 0, 0
    count = 0
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
                count += 1
            except OSError:
                pass
    return count, total


def parse_annotation_pbtxt(path: Path) -> Dict[str, Any]:
    """Parse lightweight protobuf-text fields from `annotations/<cid>.pbtxt`."""
    info: Dict[str, Any] = {
        "title": "",
        "pinned": False,
        "archived": False,
        "starred": False,
        "permission_preset": "",
    }
    if not path.exists():
        return info
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return info

    m_title = re.search(r'title:\s*"((?:[^"\\]|\\.)*)"', text)
    if m_title:
        try:
            info["title"] = bytes(m_title.group(1), "utf-8").decode("unicode_escape")
        except Exception:
            info["title"] = m_title.group(1)
    if re.search(r"\bpinned:\s*true\b", text):
        info["pinned"] = True
    if re.search(r"\barchived:\s*true\b", text):
        info["archived"] = True
    if re.search(r"\bstarred:\s*true\b", text):
        info["starred"] = True
    m_preset = re.search(r"\bpermission_preset:\s*([A-Z0-9_]+)", text)
    if m_preset:
        info["permission_preset"] = m_preset.group(1)
    return info


def _list_brain_artifacts(brain_conv_dir: Path) -> List[Dict[str, Any]]:
    """List user-facing artifacts inside `brain/<cid>/`."""
    artifacts: List[Dict[str, Any]] = []
    if not brain_conv_dir.exists() or not brain_conv_dir.is_dir():
        return artifacts
    try:
        for entry in sorted(brain_conv_dir.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith(".") or entry.name == "scratch":
                continue
            if entry.name.endswith(".metadata.json"):
                continue
            if entry.is_file():
                try:
                    sz = entry.stat().st_size
                except OSError:
                    sz = 0
                summary = ""
                meta_file = brain_conv_dir / f"{entry.name}.metadata.json"
                if meta_file.exists():
                    try:
                        meta = json.loads(meta_file.read_text(encoding="utf-8"))
                        summary = str(meta.get("summary", ""))
                    except Exception:
                        pass
                artifacts.append(
                    {
                        "name": entry.name,
                        "size": sz,
                        "summary": summary,
                    }
                )
    except OSError:
        pass
    return artifacts


def _read_summaries_db(paths: AntigravityPaths) -> Dict[str, Dict[str, Any]]:
    """Read conversation summary metadata from `conversation_summaries.db`."""
    summaries: Dict[str, Dict[str, Any]] = {}
    if not paths.summaries_db.exists():
        return summaries

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(paths.summaries_db), timeout=5.0)
        conn.execute("PRAGMA query_only = ON")
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cols = [r[1] for r in cur.execute("PRAGMA table_info(conversation_summaries)")]
        if not cols:
            return summaries

        want_cols = [
            c
            for c in [
                "conversation_id",
                "title",
                "preview",
                "step_count",
                "last_modified_time",
                "workspace_uris",
                "status",
                "source",
                "project_id",
                "agent_name",
                "parent_conversation_id",
                "nesting_depth",
                "last_user_input_time",
                "group_id",
            ]
            if c in cols
        ]
        sql = f"SELECT {', '.join(want_cols)} FROM conversation_summaries"
        for row in cur.execute(sql):
            d = dict(row)
            cid = str(d.get("conversation_id", "")).strip()
            if not cid:
                continue
            uris_raw = d.get("workspace_uris", "") or ""
            workspace_uris: List[str] = []
            if uris_raw:
                try:
                    parsed = json.loads(uris_raw)
                    if isinstance(parsed, list):
                        workspace_uris = [str(u) for u in parsed if u]
                except Exception:
                    workspace_uris = [uris_raw]
            d["workspace_uris_list"] = workspace_uris
            summaries[cid] = d
    except sqlite3.Error:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return summaries


def _read_safe_app_storage(paths: AntigravityPaths) -> Dict[str, Any]:
    """Read allowlisted non-secret UI state keys from `app_storage.json`."""
    if not paths.app_storage_json or not paths.app_storage_json.exists():
        return {}
    try:
        data = json.loads(paths.app_storage_json.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {k: data[k] for k in SAFE_APP_STORAGE_KEYS if k in data}
    except Exception:
        return {}


def scan_installation(
    paths: AntigravityPaths,
    exclude_preset: str = "smart",
    custom_excludes: Sequence[str] = (),
) -> Dict[str, Any]:
    """Perform a complete read-only scan of an Antigravity installation."""
    exclude_patterns = resolve_exclude_patterns(exclude_preset, custom_excludes)
    proc_status = detect_antigravity_running(paths)
    safe_app_storage = _read_safe_app_storage(paths)

    pinned_convs: set[str] = set()
    try:
        raw_pinned = safe_app_storage.get("pinned_conversations_order")
        if isinstance(raw_pinned, str):
            pinned_convs = set(json.loads(raw_pinned))
        elif isinstance(raw_pinned, list):
            pinned_convs = set(raw_pinned)
    except Exception:
        pass

    pinned_projects: set[str] = set()
    try:
        raw_pp = safe_app_storage.get("pinnedProjectIds")
        if isinstance(raw_pp, str):
            pinned_projects = set(json.loads(raw_pp))
        elif isinstance(raw_pp, list):
            pinned_projects = set(raw_pp)
    except Exception:
        pass

    # 1. Load project definitions from ~/.gemini/config/projects/*.json
    projects_by_id: Dict[str, Dict[str, Any]] = {}
    if paths.projects_dir.exists():
        for pf in sorted(paths.projects_dir.glob("*.json")):
            try:
                pdata = json.loads(pf.read_text(encoding="utf-8"))
            except Exception:
                continue
            pid = str(pdata.get("id") or pf.stem)
            name = str(pdata.get("name") or pid)
            sidecar = pdata.get("sidecar")
            resources = []
            raw_res = (pdata.get("projectResources") or {}).get("resources") or []
            for idx, r in enumerate(raw_res):
                if not isinstance(r, dict):
                    continue
                folder_uri = str(r.get("folderUri") or "")
                local_path = uri_to_path(folder_uri) if folder_uri else ""
                p_obj = Path(local_path) if local_path else None
                exists = bool(p_obj and p_obj.exists() and p_obj.is_dir())
                smart_files = 0
                smart_bytes = 0
                full_files = 0
                full_bytes = 0
                has_git = False
                has_agents = False
                if exists and p_obj is not None:
                    filtered = walk_filtered_files(p_obj, exclude_patterns)
                    smart_files = len(filtered)
                    smart_bytes = sum(sz for _, _, sz in filtered)
                    full_files, full_bytes = _dir_stats(p_obj)
                    has_git = (p_obj / ".git").exists()
                    has_agents = any((p_obj / d).exists() for d in (".agents", ".agent", "GEMINI.md", "AGENTS.md"))
                resources.append(
                    {
                        "index": idx,
                        "folder_uri": folder_uri,
                        "local_path": local_path,
                        "exists": exists,
                        "file_count": smart_files,
                        "size_bytes": smart_bytes,
                        "full_file_count": full_files,
                        "full_size_bytes": full_bytes,
                        "has_git": has_git,
                        "has_agents": has_agents,
                    }
                )

            projects_by_id[pid] = {
                "id": pid,
                "name": name,
                "config_file": pf.name,
                "config_size": pf.stat().st_size,
                "is_sidecar": bool(sidecar),
                "sidecar_id": (sidecar or {}).get("sidecarId", "") if isinstance(sidecar, dict) else "",
                "is_workspace_only": bool(pdata.get("isWorkspaceOnly", False)),
                "pinned": pid in pinned_projects,
                "resources": resources,
                "workspace_file_count": sum(r["file_count"] for r in resources),
                "workspace_size_bytes": sum(r["size_bytes"] for r in resources),
                "workspace_full_size_bytes": sum(r["full_size_bytes"] for r in resources),
                "chats": [],
                "subagent_chat_count": 0,
                "chats_size_bytes": 0,
                "has_config": True,
            }

    # 2. Discover all conversations (summaries DB + conversations/ folder + annotations/ + brain/)
    summaries = _read_summaries_db(paths)
    conv_ids: set[str] = set(summaries.keys())

    conv_files_map: Dict[str, List[Path]] = {}
    if paths.conversations_dir.exists():
        for f in paths.conversations_dir.iterdir():
            if not f.is_file():
                continue
            # Match `<uuid>.db` or legacy `<uuid>.pb`; skip `-wal` / `-shm` as separate IDs
            if f.name.endswith(".db-wal") or f.name.endswith(".db-shm"):
                continue
            if f.suffix in (".db", ".pb"):
                cid = f.stem
                conv_ids.add(cid)
                conv_files_map.setdefault(cid, []).append(f)

    chats_by_id: Dict[str, Dict[str, Any]] = {}
    for cid in sorted(conv_ids):
        s = summaries.get(cid, {})
        ann_path = paths.annotations_dir / f"{cid}.pbtxt"
        ann = parse_annotation_pbtxt(ann_path)
        brain_path = paths.brain_dir / cid

        db_files = conv_files_map.get(cid, [])
        db_size = 0
        for df in db_files:
            try:
                db_size += df.stat().st_size
                # Include pending WAL size in estimate
                wal = Path(str(df) + "-wal")
                if wal.exists():
                    db_size += wal.stat().st_size
            except OSError:
                pass

        brain_file_count, brain_size = _dir_stats(brain_path)
        ann_size = ann_path.stat().st_size if ann_path.exists() else 0
        artifacts = _list_brain_artifacts(brain_path)

        title = ann["title"] or str(s.get("title") or "").strip()
        preview = str(s.get("preview") or "").strip()
        agent_name = str(s.get("agent_name") or "").strip()
        parent_id = str(s.get("parent_conversation_id") or "").strip()
        project_id = str(s.get("project_id") or "").strip()
        if not project_id:
            project_id = "outside-of-project"

        if not title:
            if agent_name:
                title = f"[Agent: {agent_name}] {preview[:60]}".strip()
            elif preview:
                title = preview[:70]
            else:
                title = f"Chat {cid[:8]}"

        transcript_exists = (
            brain_path / ".system_generated" / "logs" / "transcript.jsonl"
        ).exists()

        chats_by_id[cid] = {
            "id": cid,
            "title": title,
            "preview": preview[:160],
            "project_id": project_id,
            "parent_conversation_id": parent_id,
            "nesting_depth": int(s.get("nesting_depth") or 0),
            "agent_name": agent_name,
            "step_count": int(s.get("step_count") or 0),
            "last_modified_time": str(s.get("last_modified_time") or ""),
            "status": str(s.get("status") or ""),
            "group_id": str(s.get("group_id") or ""),
            "workspace_uris": s.get("workspace_uris_list", []),
            "pinned": ann["pinned"] or (cid in pinned_convs),
            "archived": ann["archived"],
            "starred": ann["starred"],
            "permission_preset": ann["permission_preset"],
            "has_db": any(f.suffix == ".db" for f in db_files),
            "has_legacy_pb": any(f.suffix == ".pb" for f in db_files),
            "has_brain": brain_path.exists(),
            "has_annotation": ann_path.exists(),
            "has_transcript": transcript_exists,
            "db_size_bytes": db_size,
            "brain_size_bytes": brain_size,
            "brain_file_count": brain_file_count,
            "annotation_size_bytes": ann_size,
            "size_bytes": db_size + brain_size + ann_size,
            "artifacts": artifacts,
            "children": [],
            "descendant_ids": [],
            "subtree_size_bytes": db_size + brain_size + ann_size,
        }

    # Build parent -> child hierarchy (recursively attaching subagents to roots)
    children_map: Dict[str, List[str]] = {}
    for cid, chat in chats_by_id.items():
        pid = chat["parent_conversation_id"]
        if pid and pid in chats_by_id and pid != cid:
            children_map.setdefault(pid, []).append(cid)

    def _collect_descendants(cid: str, visited: set[str]) -> List[str]:
        out: List[str] = []
        for ch_id in children_map.get(cid, []):
            if ch_id in visited:
                continue
            visited.add(ch_id)
            out.append(ch_id)
            out.extend(_collect_descendants(ch_id, visited))
        return out

    top_level_ids: List[str] = []
    for cid, chat in chats_by_id.items():
        parent_id = chat["parent_conversation_id"]
        if not parent_id or parent_id not in chats_by_id or parent_id == cid:
            top_level_ids.append(cid)

    for cid in top_level_ids:
        chat = chats_by_id[cid]
        desc = _collect_descendants(cid, {cid})
        chat["descendant_ids"] = desc
        chat["children"] = [
            {
                "id": did,
                "title": chats_by_id[did]["title"],
                "agent_name": chats_by_id[did]["agent_name"],
                "step_count": chats_by_id[did]["step_count"],
                "last_modified_time": chats_by_id[did]["last_modified_time"],
                "size_bytes": chats_by_id[did]["size_bytes"],
                "nesting_depth": chats_by_id[did]["nesting_depth"],
                "parent_conversation_id": chats_by_id[did]["parent_conversation_id"],
            }
            for did in desc
        ]
        chat["subtree_size_bytes"] = chat["size_bytes"] + sum(
            chats_by_id[did]["size_bytes"] for did in desc
        )

    # Sort top-level chats newest first
    top_level_ids.sort(
        key=lambda cid: chats_by_id[cid]["last_modified_time"], reverse=True
    )

    # Assign top-level chats to projects or standalone
    standalone_chats: List[Dict[str, Any]] = []
    for cid in top_level_ids:
        chat = chats_by_id[cid]
        pid = chat["project_id"]
        if pid == "outside-of-project" or not pid:
            standalone_chats.append(chat)
        elif pid in projects_by_id:
            projects_by_id[pid]["chats"].append(chat)
        else:
            # Implicit/orphaned project referenced by chats even without project JSON
            ws_uris = chat.get("workspace_uris", [])
            inferred_name = f"Projekt {pid[:8]}"
            resources = []
            for idx, u in enumerate(ws_uris):
                lp = uri_to_path(u)
                if lp:
                    inferred_name = Path(lp).name or inferred_name
                p_obj = Path(lp) if lp else None
                exists = bool(p_obj and p_obj.exists() and p_obj.is_dir())
                smart_files, smart_bytes = 0, 0
                full_files, full_bytes = 0, 0
                if exists and p_obj is not None:
                    filtered = walk_filtered_files(p_obj, exclude_patterns)
                    smart_files = len(filtered)
                    smart_bytes = sum(sz for _, _, sz in filtered)
                    full_files, full_bytes = _dir_stats(p_obj)
                resources.append(
                    {
                        "index": idx,
                        "folder_uri": u,
                        "local_path": lp,
                        "exists": exists,
                        "file_count": smart_files,
                        "size_bytes": smart_bytes,
                        "full_file_count": full_files,
                        "full_size_bytes": full_bytes,
                        "has_git": bool(exists and p_obj and (p_obj / ".git").exists()),
                        "has_agents": False,
                    }
                )
            projects_by_id[pid] = {
                "id": pid,
                "name": inferred_name,
                "config_file": "",
                "config_size": 0,
                "is_sidecar": False,
                "sidecar_id": "",
                "is_workspace_only": True,
                "pinned": pid in pinned_projects,
                "resources": resources,
                "workspace_file_count": sum(r["file_count"] for r in resources),
                "workspace_size_bytes": sum(r["size_bytes"] for r in resources),
                "workspace_full_size_bytes": sum(r["full_size_bytes"] for r in resources),
                "chats": [chat],
                "subagent_chat_count": 0,
                "chats_size_bytes": 0,
                "has_config": False,
            }

    projects_list: List[Dict[str, Any]] = []
    for pid, proj in projects_by_id.items():
        proj["chat_count"] = len(proj["chats"])
        proj["subagent_chat_count"] = sum(
            len(c["descendant_ids"]) for c in proj["chats"]
        )
        proj["chats_size_bytes"] = sum(c["subtree_size_bytes"] for c in proj["chats"])
        proj["total_size_bytes"] = (
            proj["config_size"]
            + proj["workspace_size_bytes"]
            + proj["chats_size_bytes"]
        )
        projects_list.append(proj)

    # Sort: normal workspace projects first, sidecars last, then alphabetically
    projects_list.sort(key=lambda p: (p["is_sidecar"], not p["pinned"], p["name"].lower()))

    # 3. Global Config & Customizations
    global_config_items: List[Dict[str, Any]] = []

    def _add_cfg_item(item_id: str, label: str, desc: str, item_paths: List[Path]) -> None:
        existing = [p for p in item_paths if p.exists()]
        if not existing:
            return
        fc, sz = 0, 0
        for ep in existing:
            c, s = _dir_stats(ep)
            fc += c
            sz += s
        global_config_items.append(
            {
                "id": item_id,
                "label": label,
                "description": desc,
                "file_count": fc,
                "size_bytes": sz,
                "paths": [str(ep) for ep in existing],
            }
        )

    _add_cfg_item(
        "config_json",
        "Einstellungen & Theme (config.json)",
        "User-Settings, Theme-Farben, Berechtigungs-Presets & Plugin-Registry",
        [paths.config_json],
    )
    _add_cfg_item(
        "mcp_config",
        "MCP-Server Konfiguration (mcp_config.json)",
        "Verbundene MCP-Server & Tool-Integrationen",
        [paths.mcp_config_json],
    )
    _add_cfg_item(
        "antigravity_state",
        "App-Status & Migrationen (antigravity_state.pbtxt)",
        "Onboarding-Status, letztes Modell & interne Migrations-Flags",
        [paths.state_pbtxt],
    )
    _add_cfg_item(
        "global_rules_skills",
        "Globale Rules, Skills & Hooks",
        "GEMINI.md, AGENTS.md, ~/.gemini/config/rules, skills, workflows & hooks",
        [paths.config_dir / name for name in GLOBAL_RULE_SKILL_ENTRIES],
    )
    _add_cfg_item(
        "sidecars",
        "Sidecars & Sidecar-Daten",
        "Konfigurationen und Laufzeitdaten von Sidecars (z. B. Swarm Board)",
        [paths.sidecars_config_dir, paths.sidecar_data_dir],
    )

    # 4. Plugins & Themes
    plugin_names: set[str] = set()
    for base in (paths.plugins_config_dir, paths.plugin_data_dir, paths.secplugins_dir):
        if base.exists() and base.is_dir():
            for entry in base.iterdir():
                if entry.is_dir():
                    plugin_names.add(entry.name)

    plugins_list: List[Dict[str, Any]] = []
    for pname in sorted(plugin_names, key=str.lower):
        p_cfg = paths.plugins_config_dir / pname
        p_data = paths.plugin_data_dir / pname
        p_sec = paths.secplugins_dir / pname
        fc, sz = 0, 0
        for p in (p_cfg, p_data, p_sec):
            c, s = _dir_stats(p)
            fc += c
            sz += s
        if fc == 0 and not p_cfg.exists():
            continue
        display_name = pname
        version = ""
        description = ""
        manifest_file = p_cfg / "plugin.json"
        if manifest_file.exists():
            try:
                pm = json.loads(manifest_file.read_text(encoding="utf-8"))
                display_name = str(pm.get("displayName") or pm.get("name") or pname)
                version = str(pm.get("version") or "")
                description = str(pm.get("description") or "")
            except Exception:
                pass
        plugins_list.append(
            {
                "id": pname,
                "name": display_name,
                "version": version,
                "description": description,
                "has_config": p_cfg.exists(),
                "has_data": p_data.exists(),
                "has_secplugin": p_sec.exists(),
                "file_count": fc,
                "size_bytes": sz,
            }
        )

    # 5. Extras
    extras_list: List[Dict[str, Any]] = []
    if paths.scratch_dir.exists():
        fc, sz = _dir_stats(paths.scratch_dir)
        extras_list.append(
            {
                "id": "scratch",
                "label": "Scratch-Ordner (~/.gemini/antigravity/scratch)",
                "description": "Lokale Scratch-Projekte und temporäre Arbeitsordner",
                "file_count": fc,
                "size_bytes": sz,
            }
        )
    if paths.tempmedia_dir.exists():
        fc, sz = _dir_stats(paths.tempmedia_dir)
        extras_list.append(
            {
                "id": "tempmedia",
                "label": "Temp Media Storage (brain/tempmediaStorage)",
                "description": "Zwischengespeicherte Bilder und Medien-Uploads",
                "file_count": fc,
                "size_bytes": sz,
            }
        )
    if safe_app_storage:
        encoded = json.dumps(safe_app_storage, ensure_ascii=False).encode("utf-8")
        extras_list.append(
            {
                "id": "app_ui_state",
                "label": "UI-Layout, Pins & Artefakt-Kommentare",
                "description": "Sichere UI-Einstellungen aus app_storage.json (ohne Tokens/Cookies)",
                "file_count": 1,
                "size_bytes": len(encoded),
                "keys": sorted(safe_app_storage.keys()),
            }
        )

    total_chats_all = len(chats_by_id)
    total_top_chats = len(top_level_ids)
    total_size = (
        sum(p["total_size_bytes"] for p in projects_list)
        + sum(c["subtree_size_bytes"] for c in standalone_chats)
        + sum(g["size_bytes"] for g in global_config_items)
        + sum(pl["size_bytes"] for pl in plugins_list)
        + sum(e["size_bytes"] for e in extras_list)
    )

    return {
        "host": {
            "os": platform.system(),
            "platform": platform.platform(),
            "home_dir": str(Path.home()),
            "gemini_dir": str(paths.gemini_dir),
            "antigravity_dir": str(paths.antigravity_dir),
            "config_dir": str(paths.config_dir),
            "appdata_dir": str(paths.appdata_dir) if paths.appdata_dir else "",
            "antigravity_running": proc_status["running"],
            "antigravity_processes": proc_status["processes"],
        },
        "exclude_preset": exclude_preset,
        "exclude_patterns": exclude_patterns,
        "summary": {
            "project_count": len(projects_list),
            "workspace_project_count": sum(1 for p in projects_list if not p["is_sidecar"]),
            "top_level_chat_count": total_top_chats,
            "total_chat_count": total_chats_all,
            "subagent_chat_count": total_chats_all - total_top_chats,
            "standalone_chat_count": len(standalone_chats),
            "plugin_count": len(plugins_list),
            "total_size_bytes": total_size,
            "total_size_human": format_bytes(total_size),
        },
        "projects": projects_list,
        "standalone_chats": standalone_chats,
        "global_config": global_config_items,
        "plugins": plugins_list,
        "extras": extras_list,
        "all_chats_index": {
            cid: {
                "id": c["id"],
                "title": c["title"],
                "project_id": c["project_id"],
                "parent_conversation_id": c["parent_conversation_id"],
                "agent_name": c["agent_name"],
                "step_count": c["step_count"],
                "last_modified_time": c["last_modified_time"],
                "size_bytes": c["size_bytes"],
                "descendant_ids": c["descendant_ids"],
            }
            for cid, c in chats_by_id.items()
        },
    }


def extract_transcript_preview(transcript_text: str, max_messages: int = 80) -> List[Dict[str, Any]]:
    """Parse `transcript.jsonl` text into clean user/assistant preview turns."""
    messages: List[Dict[str, Any]] = []
    for line in transcript_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        src = str(obj.get("source") or obj.get("type") or "")
        content = obj.get("content")
        created_at = str(obj.get("created_at") or "")
        step_index = obj.get("step_index")
        tool_calls = obj.get("tool_calls") or []
        model = str(obj.get("model") or "")

        text_parts: List[str] = []
        if isinstance(content, str) and content.strip():
            text_parts.append(content.strip())
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, str) and item.strip():
                    text_parts.append(item.strip())
                elif isinstance(item, dict):
                    t = item.get("text") or item.get("content")
                    if isinstance(t, str) and t.strip():
                        text_parts.append(t.strip())

        role = "system"
        low = src.lower()
        if "user" in low:
            role = "user"
        elif "model" in low or "assistant" in low or "planner" in low or model:
            role = "assistant"
        elif "tool" in low:
            role = "tool"

        if not text_parts and tool_calls:
            names = []
            for tc in tool_calls:
                if isinstance(tc, dict):
                    names.append(str(tc.get("name") or tc.get("tool") or "tool"))
            if names:
                text_parts.append("Tools: " + ", ".join(names))

        if not text_parts:
            continue

        messages.append(
            {
                "step_index": step_index,
                "role": role,
                "source": src,
                "model": model,
                "created_at": created_at,
                "text": "\n".join(text_parts),
            }
        )
        if len(messages) >= max_messages:
            break
    return messages


def render_transcript_markdown(title: str, cid: str, messages: Sequence[Dict[str, Any]]) -> str:
    """Render parsed transcript preview messages as clean Markdown."""
    lines = [
        f"# {title}",
        "",
        f"- **Conversation ID**: `{cid}`",
        f"- **Nachrichten**: {len(messages)}",
        "",
        "---",
        "",
    ]
    for m in messages:
        role_label = {
            "user": "Benutzer",
            "assistant": "Antigravity",
            "tool": "Tool",
            "system": "System",
        }.get(m.get("role", ""), m.get("role", ""))
        ts = m.get("created_at") or ""
        header = f"### {role_label}" + (f" ({ts[:19]})" if ts else "")
        lines.append(header)
        lines.append("")
        lines.append(str(m.get("text") or ""))
        lines.append("")
    return "\n".join(lines)


def read_live_chat_preview(paths: AntigravityPaths, cid: str, max_messages: int = 80) -> Dict[str, Any]:
    """Read transcript preview and artifacts for a live local conversation."""
    brain_dir = paths.brain_dir / cid
    artifacts = _list_brain_artifacts(brain_dir)
    tpath = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    messages: List[Dict[str, Any]] = []
    if tpath.exists():
        try:
            text = tpath.read_text(encoding="utf-8", errors="replace")
            messages = extract_transcript_preview(text, max_messages=max_messages)
        except OSError:
            pass
    return {
        "conversation_id": cid,
        "artifacts": artifacts,
        "messages": messages,
    }
