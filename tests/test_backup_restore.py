"""Comprehensive automated tests for Universal Antigravity Backup & Restore Tool."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agbackup.backup import build_default_selection, create_backup, sqlite_safe_backup
from agbackup.exclude import is_excluded, resolve_exclude_patterns
from agbackup.paths import (
    AntigravityPaths,
    build_uri_replacements,
    path_to_uri,
    resolve_paths,
    uri_to_path,
)
from agbackup.protobuf_wire import (
    WIRE_LEN,
    WIRE_VARINT,
    encode_agyhub_summaries_pb,
    encode_varint,
    encode_wire_fields,
    parse_agyhub_summaries_pb,
    parse_wire_fields,
    rewrite_uris_in_protobuf,
)
from agbackup.restore import (
    DEFAULT_SUMMARIES_SCHEMA_SQL,
    build_default_restore_selection,
    inspect_backup,
    list_backups_in_dir,
    read_backup_chat_preview,
    restore_backup,
)
from agbackup.scanner import read_live_chat_preview, scan_installation
from agbackup.verify import verify_backup
from agbackup.webui import create_server


def _build_fake_raw_summary(title: str, uri_unencoded: str, uri_encoded: str, project_id: str) -> bytes:
    """Build a realistic nested protobuf message matching Antigravity's raw_summary layout."""
    nested_ws = encode_wire_fields(
        [
            (1, WIRE_LEN, uri_unencoded.encode("utf-8")),
            (3, WIRE_LEN, b""),
        ]
    )
    return encode_wire_fields(
        [
            (1, WIRE_LEN, title.encode("utf-8")),
            (2, WIRE_VARINT, encode_varint(42)),
            (9, WIRE_LEN, nested_ws),
            (7, WIRE_LEN, uri_encoded.encode("utf-8")),
            (18, WIRE_LEN, project_id.encode("utf-8")),
        ]
    )


def _create_sandbox_installation(root: Path) -> tuple[AntigravityPaths, Path, Path]:
    """Create a realistic isolated Antigravity installation with 2 projects, chats, subagents, plugins, configs."""
    gemini = root / ".gemini"
    appdata = root / "AppData" / "Antigravity"
    paths = resolve_paths(gemini_dir=gemini, appdata_dir=appdata)

    for d in [
        paths.projects_dir,
        paths.plugins_config_dir,
        paths.conversations_dir,
        paths.brain_dir,
        paths.annotations_dir,
        paths.plugin_data_dir,
        paths.sidecar_data_dir,
        paths.scratch_dir,
        paths.tempmedia_dir,
        appdata,
    ]:
        d.mkdir(parents=True, exist_ok=True)

    # Create 2 realistic project folders on disk
    proj_a_dir = root / "Workspaces" / "AlphaApp"
    (proj_a_dir / "src").mkdir(parents=True)
    (proj_a_dir / "src" / "main.py").write_text("print('alpha')\n", encoding="utf-8")
    (proj_a_dir / "README.md").write_text("# AlphaApp\n", encoding="utf-8")
    # Excluded cache folder inside project A
    (proj_a_dir / "node_modules" / "pkg").mkdir(parents=True)
    (proj_a_dir / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;", encoding="utf-8")

    proj_b_dir = root / "Workspaces" / "BetaSite"
    proj_b_dir.mkdir(parents=True)
    (proj_b_dir / "index.html").write_text("<h1>Beta</h1>", encoding="utf-8")

    pid_a = "11111111-1111-4111-8111-111111111111"
    pid_b = "22222222-2222-4222-8222-222222222222"

    uri_a_enc = path_to_uri(str(proj_a_dir), encode_colon=True)
    uri_a_raw = path_to_uri(str(proj_a_dir), encode_colon=False)
    uri_b_enc = path_to_uri(str(proj_b_dir), encode_colon=True)
    uri_b_raw = path_to_uri(str(proj_b_dir), encode_colon=False)

    (paths.projects_dir / f"{pid_a}.json").write_text(
        json.dumps(
            {
                "id": pid_a,
                "name": "AlphaApp",
                "projectResources": {"resources": [{"folderUri": uri_a_enc}]},
                "permissionGrants": {"v2Migrated": True},
                "settings": {},
                "isWorkspaceOnly": False,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (paths.projects_dir / f"{pid_b}.json").write_text(
        json.dumps(
            {
                "id": pid_b,
                "name": "BetaSite",
                "projectResources": {"resources": [{"folderUri": uri_b_enc}]},
                "permissionGrants": {"v2Migrated": True},
                "settings": {},
                "isWorkspaceOnly": False,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Conversations:
    # c1: top-level chat in AlphaApp (with WAL mode enabled!)
    # c1_sub: child subagent chat of c1
    # c2: top-level chat in BetaSite
    # c3: standalone chat (outside-of-project)
    c1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    c1_sub = "aaaa1111-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    c2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    c3 = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

    def _make_conv_db(cid: str, note_text: str, use_wal: bool = False) -> None:
        dbp = paths.conversations_dir / f"{cid}.db"
        conn = sqlite3.connect(str(dbp))
        if use_wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE trajectory_meta (trajectory_id TEXT PRIMARY KEY, cascade_id TEXT)")
        conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_payload BLOB)")
        conn.execute("INSERT INTO trajectory_meta VALUES (?, ?)", (f"traj-{cid[:8]}", cid))
        conn.execute("INSERT INTO steps VALUES (0, ?)", (note_text.encode("utf-8"),))
        conn.commit()
        if not use_wal:
            conn.close()
        else:
            # Leave WAL uncheckpointed while closing gently or keep WAL file present
            conn.execute("INSERT INTO steps VALUES (1, ?)", (b"wal-frame-data",))
            conn.commit()
            conn.close()

    _make_conv_db(c1, "Alpha main step", use_wal=True)
    _make_conv_db(c1_sub, "Alpha subagent step")
    _make_conv_db(c2, "Beta step")
    _make_conv_db(c3, "Standalone step")

    # Brain directories + artifacts + transcripts
    for cid, user_msg, art_name in [
        (c1, "Baue AlphaApp", "plan.md"),
        (c1_sub, "Subagent Aufgabe", ""),
        (c2, "Baue BetaSite", ""),
        (c3, "Allgemeine Frage", "notes.md"),
    ]:
        bdir = paths.brain_dir / cid
        logs = bdir / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "transcript.jsonl").write_text(
            json.dumps({"step_index": 0, "source": "user", "created_at": "2026-12-22T10:00:00Z", "content": user_msg})
            + "\n"
            + json.dumps({"step_index": 1, "source": "assistant", "created_at": "2026-12-22T10:00:05Z", "content": "Erledigt!"})
            + "\n",
            encoding="utf-8",
        )
        if art_name:
            (bdir / art_name).write_text(f"# Artifact for {cid}\n", encoding="utf-8")

    # Annotations
    (paths.annotations_dir / f"{c1}.pbtxt").write_text(
        'title:"Alpha Hauptchat" pinned:true permission_preset:AGENT_PERMISSION_PRESET_TURBO\n',
        encoding="utf-8",
    )
    (paths.annotations_dir / f"{c3}.pbtxt").write_text(
        'title:"Freier Chat"\n',
        encoding="utf-8",
    )

    # conversation_summaries.db + agyhub_summaries_proto.pb
    sconn = sqlite3.connect(str(paths.summaries_db))
    for stmt in DEFAULT_SUMMARIES_SCHEMA_SQL:
        sconn.execute(stmt)
    sconn.execute("INSERT INTO search_schema_version VALUES (4)")

    raw_c1 = _build_fake_raw_summary("Alpha Hauptchat", uri_a_raw, uri_a_enc, pid_a)
    raw_c1_sub = _build_fake_raw_summary("", uri_a_raw, uri_a_enc, pid_a)
    raw_c2 = _build_fake_raw_summary("Beta Design", uri_b_raw, uri_b_enc, pid_b)
    raw_c3 = _build_fake_raw_summary("Freier Chat", "", "", "outside-of-project")

    rows = [
        (c1, "Alpha Hauptchat", "Baue AlphaApp", 12, "2026-12-22 10:00:00+00:00", json.dumps([uri_a_enc]), "CASCADE_RUN_STATUS_IDLE", "", pid_a, "", "", 0, "", "", 0, 0, "2026-12-22 10:00:00+00:00", 10, "antigravity", raw_c1, ""),
        (c1_sub, "", "Subagent", 5, "2026-12-22 09:55:00+00:00", json.dumps([uri_a_enc]), "CASCADE_RUN_STATUS_IDLE", "", pid_a, "worker", c1, 1, "", "", 0, 0, "2026-12-22 09:55:00+00:00", 4, "antigravity", raw_c1_sub, ""),
        (c2, "Beta Design", "Baue BetaSite", 8, "2026-12-21 15:00:00+00:00", json.dumps([uri_b_enc]), "CASCADE_RUN_STATUS_IDLE", "", pid_b, "", "", 0, "", "", 0, 0, "2026-12-21 15:00:00+00:00", 6, "antigravity", raw_c2, ""),
        (c3, "Freier Chat", "Allgemeine Frage", 4, "2026-12-20 12:00:00+00:00", "", "CASCADE_RUN_STATUS_IDLE", "", "outside-of-project", "", "", 0, "", "", 0, 0, "2026-12-20 12:00:00+00:00", 2, "antigravity", raw_c3, ""),
    ]
    sconn.executemany(
        """INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    sconn.execute(
        """INSERT INTO conversations_fts (conversation_id, chunk_index, chunk_first_step, chunk_last_step,
           last_modified_time, step_count, last_step_created_at, archived, user_step_byte_offsets,
           agent_step_byte_offsets, title, workspace, project, user_body, agent_body)
           VALUES (?, -1, 0, 0, '2026-12-22', 12, '', 0, '', '', 'Alpha Hauptchat', ?, 'AlphaApp', 'Baue AlphaApp', 'Erledigt')""",
        (c1, uri_a_enc),
    )
    sconn.execute("INSERT INTO conversation_parents VALUES (?, ?)", (c1_sub, c1))
    sconn.commit()
    sconn.close()

    paths.agyhub_summaries_pb.write_bytes(
        encode_agyhub_summaries_pb({c1: raw_c1, c1_sub: raw_c1_sub, c2: raw_c2, c3: raw_c3})
    )

    # Configs, Plugins, Extras, and a SECRET file that must NEVER be backed up!
    paths.config_json.write_text(
        json.dumps(
            {
                "plugins": {"demo-theme": {"enabled": True}},
                "userSettings": {"permissionPreset": "AGENT_PERMISSION_PRESET_AUTO"},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    paths.mcp_config_json.write_text(json.dumps({"mcpServers": {"demo": {"command": "echo"}}}), encoding="utf-8")
    paths.state_pbtxt.write_text("product_skin: PRODUCT_SKIN_DEVELOPER\n", encoding="utf-8")
    (paths.antigravity_dir / "mcp_oauth_tokens.json").write_text('{"secret_token": "DO_NOT_BACKUP"}', encoding="utf-8")

    # Plugin
    p_dir = paths.plugins_config_dir / "demo-theme"
    p_dir.mkdir(parents=True)
    (p_dir / "plugin.json").write_text(json.dumps({"name": "demo-theme", "displayName": "Demo Theme", "version": "1.2.0"}), encoding="utf-8")
    (paths.plugin_data_dir / "demo-theme").mkdir(parents=True)
    (paths.plugin_data_dir / "demo-theme" / "prefs.json").write_text('{"dark": true}', encoding="utf-8")

    # Scratch & Tempmedia
    (paths.scratch_dir / "note.txt").write_text("scratch content", encoding="utf-8")
    (paths.tempmedia_dir / "pic.bin").write_bytes(b"\x89PNG\r\n\x1a\nDEMO")

    # app_storage.json with BOTH safe keys and secret-like keys
    c1_art_uri = path_to_uri(str(paths.brain_dir / c1 / "plan.md"), encode_colon=True)
    paths.app_storage_json.write_text(
        json.dumps(
            {
                "projectsOrder": json.dumps([pid_a, pid_b]),
                "pinnedProjectIds": json.dumps([pid_a]),
                "pinned_conversations_order": json.dumps([c1]),
                "projectsGroupBy": "location",
                "comments": json.dumps({"files": {}, "artifacts": {c1_art_uri: {"comments": ["gut"]}}}),
                "agy.onboarding.lastLoginUsername": "SENSITIVE_DO_NOT_COPY",
            }
        ),
        encoding="utf-8",
    )

    return paths, proj_a_dir, proj_b_dir


class TestAntigravityBackupTool(unittest.TestCase):
    def test_uri_path_roundtrip_and_replacements(self) -> None:
        win_path = r"C:\Users\Max Mustermann\Documents\My Project"
        uri_enc = path_to_uri(win_path, encode_colon=True)
        uri_raw = path_to_uri(win_path, encode_colon=False)
        self.assertTrue(uri_enc.startswith("file:///c%3A/Users/Max%20Mustermann/"))
        self.assertTrue(uri_raw.startswith("file:///c:/Users/Max%20Mustermann/"))
        if os.name == "nt":
            self.assertEqual(uri_to_path(uri_enc), win_path)
            self.assertEqual(uri_to_path(uri_raw), win_path)

        repls = build_uri_replacements(r"C:\OldUser\MyProject", r"D:\Projects\MyProject")
        pairs_dict = dict(repls)
        self.assertEqual(
            pairs_dict["file:///c%3A/OldUser/MyProject"],
            "file:///d%3A/Projects/MyProject",
        )
        self.assertEqual(
            pairs_dict["file:///c:/OldUser/MyProject"],
            "file:///d:/Projects/MyProject",
        )

    def test_protobuf_roundtrip_and_uri_rewrite(self) -> None:
        pid = "3cfcf056-9b7a-47f0-8782-68ffbfbb6200"
        old_raw = "file:///c:/Users/OldUser/MyProject"
        old_enc = "file:///c%3A/Users/OldUser/MyProject"
        blob = _build_fake_raw_summary("SampleChat", old_raw, old_enc, pid)

        # Wrap into agyhub_summaries_proto.pb with an extra unknown top-level field 99
        extra = [(99, WIRE_VARINT, encode_varint(777))]
        pb_bytes = encode_agyhub_summaries_pb({"cid-1": blob}, extra)
        entries, other = parse_agyhub_summaries_pb(pb_bytes)
        self.assertEqual(entries["cid-1"], blob)
        self.assertEqual(other, extra)

        # Rewrite URIs to a LONGER destination path (forces protobuf varint lengths to grow!)
        repls = build_uri_replacements(
            r"C:\Users\OldUser\MyProject",
            r"D:\VeryLongNewWorkspaceDirectory\Migrated\MyProject_Restored",
        )
        rewritten = rewrite_uris_in_protobuf(blob, repls)
        # Must remain 100% valid protobuf!
        fields = parse_wire_fields(rewritten)
        fmap = {fn: val for fn, _, val in fields}
        self.assertEqual(fmap[1].decode("utf-8"), "SampleChat")
        self.assertEqual(fmap[18].decode("utf-8"), pid)
        self.assertIn(b"file:///d%3A/VeryLongNewWorkspaceDirectory/Migrated/MyProject_Restored", fmap[7])
        nested_fields = dict((fn, val) for fn, _, val in parse_wire_fields(fmap[9]))
        self.assertIn(b"file:///d:/VeryLongNewWorkspaceDirectory/Migrated/MyProject_Restored", nested_fields[1])

    def test_smart_excludes(self) -> None:
        pats = resolve_exclude_patterns("smart", ["*.log"])
        self.assertTrue(is_excluded("node_modules/react/index.js", False, pats))
        self.assertTrue(is_excluded("backend/.venv/lib/a.py", False, pats))
        self.assertTrue(is_excluded("rust/target/debug/app", False, pats))
        self.assertTrue(is_excluded("logs/error.log", False, pats))
        self.assertFalse(is_excluded("src/main.py", False, pats))
        self.assertFalse(is_excluded(".agents/skills/my/SKILL.md", False, pats))

    def test_full_end_to_end_selective_backup_verify_and_restore(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agb_test_") as tmp:
            root = Path(tmp)
            src_paths, proj_a_dir, proj_b_dir = _create_sandbox_installation(root / "source")

            # 1. Scan source installation
            scan = scan_installation(src_paths, exclude_preset="smart")
            self.assertEqual(scan["summary"]["project_count"], 2)
            self.assertEqual(scan["summary"]["top_level_chat_count"], 3)
            self.assertEqual(scan["summary"]["subagent_chat_count"], 1)
            self.assertEqual(scan["summary"]["plugin_count"], 1)

            alpha = next(p for p in scan["projects"] if p["name"] == "AlphaApp")
            # Smart excludes skipped node_modules!
            self.assertEqual(alpha["workspace_file_count"], 2)
            self.assertEqual(alpha["chat_count"], 1)
            self.assertEqual(alpha["subagent_chat_count"], 1)

            # Live preview works
            c1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            live_prev = read_live_chat_preview(src_paths, c1)
            self.assertEqual(len(live_prev["messages"]), 2)
            self.assertEqual(live_prev["messages"][0]["text"], "Baue AlphaApp")

            # 2. Full backup to portable .agbackup.zip
            zip_out = root / "backups" / "full_test.agbackup.zip"
            res = create_backup(
                paths=src_paths,
                output_path=zip_out,
                selection=build_default_selection(scan),
                fmt="zip",
                compress=True,
                exclude_preset="smart",
                note="Integration Test",
            )
            self.assertTrue(zip_out.exists())
            self.assertEqual(res["stats"]["project_count"], 2)
            self.assertEqual(res["stats"]["chat_count"], 4)  # 3 top + 1 subagent

            # Ensure secrets were NEVER included in the backup!
            with zipfile.ZipFile(zip_out, "r") as zf:
                names = zf.namelist()
                self.assertFalse(any("mcp_oauth_tokens" in n for n in names))
                self.assertFalse(any("node_modules" in n for n in names))
                ui_raw = zf.read("extras/app_ui_state.json").decode("utf-8")
                self.assertNotIn("SENSITIVE_DO_NOT_COPY", ui_raw)

            # 3. Verify integrity (hashes + SQLite PRAGMA integrity_check)
            ver = verify_backup(zip_out, check_sqlite=True)
            self.assertTrue(ver["ok"], f"Verify failed: {ver['errors']}")
            self.assertGreaterEqual(ver["checked_databases"], 5)  # summaries_subset + 4 chats

            # 4. List & inspect backup
            listed = list_backups_in_dir(root / "backups")
            self.assertEqual(len(listed), 1)
            backup_prev = read_backup_chat_preview(zip_out, c1)
            self.assertEqual(backup_prev["messages"][0]["text"], "Baue AlphaApp")

            # 5. SELECTIVE RESTORE into a BRAND-NEW machine with PATH REMAPPING!
            fresh_paths = resolve_paths(
                gemini_dir=root / "fresh_pc" / ".gemini",
                appdata_dir=root / "fresh_pc" / "AppData" / "Antigravity",
            )
            insp = inspect_backup(zip_out, fresh_paths)
            remapped_alpha = str(root / "fresh_pc" / "RestoredProjects" / "AlphaApp_Moved")

            # Select ONLY AlphaApp (with its chat + subagent) + demo-theme plugin (NO BetaSite, NO standalone chat!)
            sel_restore = {
                "projects": {
                    alpha["id"]: {
                        "restore_config": True,
                        "restore_files": True,
                        "chat_ids": [c1],
                        "include_subagents": True,
                        "target_paths": {"0": remapped_alpha},
                    }
                },
                "standalone_chat_ids": [],
                "include_subagents": True,
                "global_config_ids": [],
                "plugin_ids": ["demo-theme"],
                "extra_ids": [],
            }

            # Dry-run first must NOT create any files
            dry = restore_backup(zip_out, fresh_paths, selection=sel_restore, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(len(dry["projects_restored"]), 1)
            self.assertEqual(len(dry["chats_restored"]), 2)  # c1 + c1_sub
            self.assertFalse(fresh_paths.summaries_db.exists())
            self.assertFalse(Path(remapped_alpha).exists())

            # Real selective restore
            rep = restore_backup(zip_out, fresh_paths, selection=sel_restore, dry_run=False)
            self.assertEqual(len(rep["projects_restored"]), 1)
            self.assertEqual(len(rep["chats_restored"]), 2)
            self.assertEqual(rep["plugins_restored"], ["demo-theme"])

            # Verify remapped workspace files exist
            self.assertTrue((Path(remapped_alpha) / "src" / "main.py").exists())
            self.assertTrue((Path(remapped_alpha) / "README.md").exists())

            # Verify remapped folderUri in project JSON
            restored_proj_cfg = json.loads((fresh_paths.projects_dir / f"{alpha['id']}.json").read_text(encoding="utf-8"))
            expected_new_uri = path_to_uri(remapped_alpha, encode_colon=True)
            self.assertEqual(
                restored_proj_cfg["projectResources"]["resources"][0]["folderUri"],
                expected_new_uri,
            )

            # Verify BetaSite was NOT restored
            self.assertFalse((fresh_paths.projects_dir / "22222222-2222-4222-8222-222222222222.json").exists())

            # Verify WAL frame data survived SQLite online backup & restore!
            c1_db = sqlite3.connect(str(fresh_paths.conversations_dir / f"{c1}.db"))
            steps = c1_db.execute("SELECT idx, step_payload FROM steps ORDER BY idx").fetchall()
            c1_db.close()
            self.assertEqual(len(steps), 2)
            self.assertEqual(steps[1][1], b"wal-frame-data")

            # Verify conversation_summaries.db + FTS5 + agyhub_summaries_proto.pb have remapped URIs!
            sconn = sqlite3.connect(str(fresh_paths.summaries_db))
            row = sconn.execute(
                "SELECT workspace_uris, raw_summary FROM conversation_summaries WHERE conversation_id=?",
                (c1,),
            ).fetchone()
            fts_row = sconn.execute(
                "SELECT workspace FROM conversations_fts WHERE conversation_id=?",
                (c1,),
            ).fetchone()
            sconn.close()
            self.assertIn(expected_new_uri, row[0])
            self.assertIn(expected_new_uri, fts_row[0])
            self.assertIn(expected_new_uri.encode("utf-8"), row[1])
            self.assertNotIn(b"Workspaces/AlphaApp", row[1])

            proto_entries, _ = parse_agyhub_summaries_pb(fresh_paths.agyhub_summaries_pb.read_bytes())
            self.assertEqual(set(proto_entries.keys()), {c1, "aaaa1111-aaaa-4aaa-8aaa-aaaaaaaaaaaa"})
            self.assertEqual(proto_entries[c1], row[1])

            # Verify app_storage.json artifact comment URI was remapped to fresh_paths.brain_dir!
            app_st = json.loads(fresh_paths.app_storage_json.read_text(encoding="utf-8"))
            comments = json.loads(app_st["comments"])
            art_keys = list(comments["artifacts"].keys())
            self.assertEqual(len(art_keys), 1)
            self.assertIn("fresh_pc", art_keys[0])

            # Verify plugin auto-registered in fresh config.json (even though global config_json wasn't selected!)
            fresh_cfg = json.loads(fresh_paths.config_json.read_text(encoding="utf-8"))
            self.assertIn("demo-theme", fresh_cfg.get("plugins", {}))

            # 6. MERGE RESTORE into existing fresh_paths (now add ONLY standalone chat c3 with conflict_mode=skip)
            # Modify AlphaApp's main.py locally to confirm skip doesn't touch it
            (Path(remapped_alpha) / "src" / "main.py").write_text("LOCAL_EDIT", encoding="utf-8")
            sel_merge = {
                "projects": {
                    alpha["id"]: {
                        "restore_config": True,
                        "restore_files": True,
                        "chat_ids": [c1],
                        "include_subagents": True,
                        "target_paths": {"0": remapped_alpha},
                    }
                },
                "standalone_chat_ids": ["cccccccc-cccc-4ccc-8ccc-cccccccccccc"],
                "include_subagents": True,
                "global_config_ids": [],
                "plugin_ids": [],
                "extra_ids": [],
            }
            rep2 = restore_backup(zip_out, fresh_paths, selection=sel_merge, conflict_mode="skip")
            # AlphaApp skipped, c3 restored!
            self.assertEqual(len(rep2["chats_skipped"]), 2)
            self.assertEqual(len(rep2["chats_restored"]), 1)
            self.assertEqual((Path(remapped_alpha) / "src" / "main.py").read_text(encoding="utf-8"), "LOCAL_EDIT")
            self.assertTrue(Path(rep2["safety_snapshot_path"]).exists())

            # Both old chats AND newly merged c3 must now exist in summaries DB & proto cache!
            proto_entries2, _ = parse_agyhub_summaries_pb(fresh_paths.agyhub_summaries_pb.read_bytes())
            self.assertEqual(
                set(proto_entries2.keys()),
                {c1, "aaaa1111-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "cccccccc-cccc-4ccc-8ccc-cccccccccccc"},
            )

    def test_folder_backup_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agb_dir_") as tmp:
            root = Path(tmp)
            src_paths, _, _ = _create_sandbox_installation(root / "source")
            folder_out = root / "folder_backup"
            create_backup(paths=src_paths, output_path=folder_out, fmt="folder")
            self.assertTrue(verify_backup(folder_out)["ok"])

            # Tamper with a file inside folder backup -> verify MUST catch it!
            cfg_copy = folder_out / "global_config" / "config.json"
            cfg_copy.write_text('{"tampered": true}', encoding="utf-8")
            ver_bad = verify_backup(folder_out)
            self.assertFalse(ver_bad["ok"])
            self.assertTrue(any("SHA-256" in e for e in ver_bad["errors"]))

    def test_webui_http_api_and_csrf(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agb_web_") as tmp:
            root = Path(tmp)
            src_paths, _, _ = _create_sandbox_installation(root / "source")
            bdir = root / "backups"
            server, url, token = create_server(src_paths, bdir, port=0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # GET / returns HTML with injected CSRF token
                html = urllib.request.urlopen(url + "/").read().decode("utf-8")
                self.assertIn("Antigravity Backup", html)
                self.assertIn(token, html)

                # GET /api/scan
                scan = json.loads(urllib.request.urlopen(url + "/api/scan").read().decode("utf-8"))
                self.assertEqual(scan["summary"]["project_count"], 2)

                # GET /api/paths returns live diagnostics
                p_health = json.loads(urllib.request.urlopen(url + "/api/paths").read().decode("utf-8"))
                self.assertTrue(p_health["detected"])
                self.assertTrue(p_health["summaries_db_exists"])

                # POST /api/paths switches installation directory live (including auto stepping up from .gemini/antigravity)
                alt_paths, _, _ = _create_sandbox_installation(root / "alt_source")
                req_set_p = urllib.request.Request(
                    url + "/api/paths",
                    data=json.dumps(
                        {
                            "gemini_dir": str(alt_paths.antigravity_dir),
                            "appdata_dir": str(alt_paths.appdata_dir),
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-AGB-Token": token},
                    method="POST",
                )
                switched = json.loads(urllib.request.urlopen(req_set_p).read().decode("utf-8"))
                self.assertTrue(switched["detected"])
                self.assertEqual(Path(switched["gemini_dir"]).resolve(), alt_paths.gemini_dir.resolve())

                # POST without CSRF token must return 403
                req_no_tok = urllib.request.Request(
                    url + "/api/backup/start",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_no_tok)
                self.assertEqual(ctx.exception.code, 403)

                # POST with CSRF token starts backup job
                req_ok = urllib.request.Request(
                    url + "/api/backup/start",
                    data=json.dumps(
                        {
                            "backup_dir": str(bdir),
                            "backup_name": "web_test",
                            "format": "zip",
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-AGB-Token": token},
                    method="POST",
                )
                started = json.loads(urllib.request.urlopen(req_ok).read().decode("utf-8"))
                jid = started["job_id"]

                # Poll until done
                for _ in range(80):
                    job = json.loads(urllib.request.urlopen(f"{url}/api/jobs/{jid}").read().decode("utf-8"))
                    if job["status"] != "running":
                        break
                    time.sleep(0.05)
                self.assertEqual(job["status"], "done", f"Job failed: {job.get('error')}")
                self.assertTrue(Path(job["result"]["output_path"]).exists())
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
