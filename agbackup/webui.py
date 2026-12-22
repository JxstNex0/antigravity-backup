"""Local zero-dependency HTTP server and native OS dialog helpers for the Web UI."""

from __future__ import annotations

import datetime
import json
import os
import platform
import secrets
import shutil
import socket
import subprocess
import threading
import urllib.parse
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import __version__
from .backup import create_backup
from .paths import AntigravityPaths, default_backup_dir, inspect_path_health, resolve_paths
from .restore import (
    inspect_backup,
    list_backups_in_dir,
    read_backup_chat_preview,
    restore_backup,
)
from .scanner import (
    read_live_chat_preview,
    render_transcript_markdown,
    scan_installation,
)
from .verify import BackupReader, verify_backup


STATIC_INDEX = Path(__file__).parent / "static" / "index.html"


class JobManager:
    """Thread-safe manager for background backup/restore/verify tasks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}

    def start(self, kind: str, fn: Callable[[Callable[[Dict[str, Any]], None]], Any]) -> str:
        job_id = uuid.uuid4().hex[:12]
        with self._lock:
            self._jobs[job_id] = {
                "id": job_id,
                "kind": kind,
                "status": "running",
                "progress": {"phase": "init", "message": "Starting...", "current": 0, "total": 0},
                "result": None,
                "error": None,
                "started_at": datetime.datetime.now().isoformat(),
            }

        def _progress(ev: Dict[str, Any]) -> None:
            with self._lock:
                if job_id in self._jobs:
                    self._jobs[job_id]["progress"] = ev

        def _runner() -> None:
            try:
                res = fn(_progress)
                with self._lock:
                    self._jobs[job_id]["status"] = "done"
                    self._jobs[job_id]["result"] = res
            except Exception as exc:
                with self._lock:
                    self._jobs[job_id]["status"] = "error"
                    self._jobs[job_id]["error"] = str(exc)

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        return job_id

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None


def _open_in_file_manager(target_path: str) -> None:
    p = Path(target_path).expanduser().resolve()
    if not p.exists():
        p = p.parent
    system = platform.system()
    if system == "Windows":
        if p.is_file():
            subprocess.Popen(["explorer", "/select,", str(p)])
        else:
            subprocess.Popen(["explorer", str(p)])
    elif system == "Darwin":
        if p.is_file():
            subprocess.Popen(["open", "-R", str(p)])
        else:
            subprocess.Popen(["open", str(p)])
    else:
        subprocess.Popen(["xdg-open", str(p if p.is_dir() else p.parent)])


def _native_browse_dialog(mode: str = "folder", initial_dir: str = "") -> str:
    """Open a native OS folder/file picker dialog (Windows PowerShell WinForms, macOS osascript, Linux zenity)."""
    system = platform.system()
    init = str(Path(initial_dir).expanduser()) if initial_dir else str(Path.home())
    if not Path(init).exists():
        init = str(Path.home())

    if system == "Windows":
        if mode == "file":
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$d = New-Object System.Windows.Forms.OpenFileDialog; "
                f"$d.InitialDirectory = '{init.replace(chr(39), chr(39)*2)}'; "
                "$d.Filter = 'Antigravity Backup (*.zip)|*.zip|All Files (*.*)|*.*'; "
                "$d.Title = 'Select Antigravity Backup'; "
                "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.FileName }"
            )
        else:
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
                f"$d.SelectedPath = '{init.replace(chr(39), chr(39)*2)}'; "
                "$d.Description = 'Select Folder'; "
                "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }"
            )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return res.stdout.strip()

    if system == "Darwin":
        if mode == "file":
            script = 'POSIX path of (choose file with prompt "Select Antigravity Backup")'
        else:
            script = 'POSIX path of (choose folder with prompt "Select Folder")'
        res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
        return res.stdout.strip()

    # Linux zenity fallback
    cmd = ["zenity", "--file-selection"]
    if mode == "folder":
        cmd.append("--directory")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    return res.stdout.strip()


def _find_free_port(preferred: int) -> int:
    if preferred > 0:
        for port in [preferred] + list(range(preferred + 1, preferred + 40)):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", port))
                    return int(s.getsockname()[1])
                except OSError:
                    continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def create_server(
    paths: AntigravityPaths,
    default_backup_folder: Optional[Path] = None,
    port: int = 8765,
) -> tuple[ThreadingHTTPServer, str, str]:
    """Create the local HTTP server bound strictly to 127.0.0.1 with CSRF token."""
    chosen_port = _find_free_port(port)
    csrf_token = secrets.token_urlsafe(24)
    jobs = JobManager()
    bdir = (default_backup_folder or default_backup_dir()).expanduser()
    active_paths = [paths]  # Mutable single-element holder for live path switching in Web UI
    paths_lock = threading.Lock()

    def _get_paths() -> AntigravityPaths:
        with paths_lock:
            return active_paths[0]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Keep terminal output tidy
            pass

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_text(self, text: str, content_type: str = "text/plain; charset=utf-8", filename: Optional[str] = None) -> None:
            raw = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _check_csrf(self) -> bool:
            tok = self.headers.get("X-AGB-Token") or ""
            if tok != csrf_token:
                self._send_json({"error": "Invalid session token"}, status=403)
                return False
            return True

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            route = parsed.path

            try:
                if route == "/" or route == "/index.html":
                    html = STATIC_INDEX.read_text(encoding="utf-8")
                    html = html.replace("__AGB_CSRF_TOKEN__", csrf_token)
                    html = html.replace("__AGB_VERSION__", __version__)
                    self._send_text(html, content_type="text/html; charset=utf-8")
                    return

                if route == "/api/paths":
                    self._send_json(inspect_path_health(_get_paths()))
                    return

                if route == "/api/scan":
                    preset = (qs.get("exclude_preset") or ["smart"])[0]
                    custom_raw = (qs.get("custom_excludes") or [""])[0]
                    custom = [x.strip() for x in custom_raw.split(",") if x.strip()]
                    cur_paths = _get_paths()
                    data = scan_installation(cur_paths, exclude_preset=preset, custom_excludes=custom)
                    data["default_backup_dir"] = str(bdir)
                    data["path_health"] = inspect_path_health(cur_paths)
                    self._send_json(data)
                    return

                if route == "/api/backups":
                    folder = (qs.get("dir") or [str(bdir)])[0]
                    self._send_json(
                        {
                            "dir": str(Path(folder).expanduser()),
                            "backups": list_backups_in_dir(folder),
                        }
                    )
                    return

                if route.startswith("/api/jobs/"):
                    jid = route.split("/api/jobs/", 1)[1]
                    job = jobs.get(jid)
                    if not job:
                        self._send_json({"error": "Job not found"}, status=404)
                        return
                    self._send_json(job)
                    return

                if route.startswith("/api/chat-preview/live/"):
                    rest = route.split("/api/chat-preview/live/", 1)[1]
                    cur_paths = _get_paths()
                    if rest.endswith("/markdown"):
                        cid = rest[: -len("/markdown")]
                        title = (qs.get("title") or [cid])[0]
                        prev = read_live_chat_preview(cur_paths, cid, max_messages=500)
                        md = render_transcript_markdown(title, cid, prev.get("messages") or [])
                        self._send_text(md, content_type="text/markdown; charset=utf-8", filename=f"chat-{cid[:8]}.md")
                        return
                    cid = rest
                    self._send_json(read_live_chat_preview(cur_paths, cid))
                    return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            route = parsed.path

            if not self._check_csrf():
                return

            try:
                body = self._read_json_body()

                if route == "/api/paths":
                    if body.get("reset_default"):
                        new_p = resolve_paths()
                    else:
                        g_in = str(body.get("gemini_dir") or "").strip() or None
                        a_in = str(body.get("appdata_dir") or "").strip() or None
                        new_p = resolve_paths(gemini_dir=g_in, appdata_dir=a_in)
                    with paths_lock:
                        active_paths[0] = new_p
                    self._send_json(inspect_path_health(new_p))
                    return

                if route == "/api/inspect":
                    bpath = str(body.get("backup_path") or "").strip()
                    if not bpath:
                        self._send_json({"error": "No backup path provided"}, status=400)
                        return
                    self._send_json(inspect_backup(bpath, _get_paths()))
                    return

                if route == "/api/chat-preview/backup":
                    bpath = str(body.get("backup_path") or "").strip()
                    cid = str(body.get("cid") or "").strip()
                    self._send_json(read_backup_chat_preview(bpath, cid))
                    return

                if route == "/api/chat-preview/backup/markdown":
                    bpath = str(body.get("backup_path") or "").strip()
                    cid = str(body.get("cid") or "").strip()
                    prev = read_backup_chat_preview(bpath, cid, max_messages=500)
                    md = render_transcript_markdown(prev.get("title") or cid, cid, prev.get("messages") or [])
                    self._send_json({"markdown": md, "filename": f"chat-{cid[:8]}.md"})
                    return

                if route == "/api/backup/start":
                    dest_dir = Path(str(body.get("backup_dir") or bdir)).expanduser()
                    name = str(body.get("backup_name") or "").strip()
                    if not name:
                        name = "antigravity-backup_" + datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                    fmt = str(body.get("format") or "zip")
                    compress = bool(body.get("compress", True))
                    exclude_preset = str(body.get("exclude_preset") or "smart")
                    custom_excludes = body.get("custom_excludes") or []
                    note = str(body.get("note") or "")
                    selection = body.get("selection")

                    out_path = dest_dir / name

                    cur_paths = _get_paths()

                    def _run_backup(cb: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
                        return create_backup(
                            paths=cur_paths,
                            output_path=out_path,
                            selection=selection,
                            fmt=fmt,
                            compress=compress,
                            exclude_preset=exclude_preset,
                            custom_excludes=custom_excludes,
                            note=note,
                            progress_cb=cb,
                        )

                    jid = jobs.start("backup", _run_backup)
                    self._send_json({"job_id": jid})
                    return

                if route == "/api/restore/start":
                    bpath = str(body.get("backup_path") or "").strip()
                    selection = body.get("selection")
                    conflict_mode = str(body.get("conflict_mode") or "overwrite")
                    safety = bool(body.get("create_safety_snapshot", True))
                    dry_run = bool(body.get("dry_run", False))

                    cur_paths = _get_paths()

                    def _run_restore(cb: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
                        return restore_backup(
                            backup_path=bpath,
                            target_paths=cur_paths,
                            selection=selection,
                            conflict_mode=conflict_mode,
                            create_safety_snapshot=safety,
                            dry_run=dry_run,
                            progress_cb=cb,
                        )

                    jid = jobs.start("restore", _run_restore)
                    self._send_json({"job_id": jid})
                    return

                if route == "/api/verify/start":
                    bpath = str(body.get("backup_path") or "").strip()
                    check_sql = bool(body.get("check_sqlite", True))

                    def _run_verify(cb: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
                        return verify_backup(bpath, check_sqlite=check_sql, progress_cb=cb)

                    jid = jobs.start("verify", _run_verify)
                    self._send_json({"job_id": jid})
                    return

                if route == "/api/open-folder":
                    target = str(body.get("path") or "").strip()
                    if target:
                        _open_in_file_manager(target)
                    self._send_json({"ok": True})
                    return

                if route == "/api/browse-path":
                    mode = str(body.get("mode") or "folder")
                    init_dir = str(body.get("initial_dir") or "")
                    selected = _native_browse_dialog(mode=mode, initial_dir=init_dir)
                    self._send_json({"path": selected})
                    return

                if route == "/api/delete-backup":
                    bpath = str(body.get("backup_path") or "").strip()
                    p = Path(bpath).expanduser().resolve()
                    # Safety guard: verify it is genuinely an Antigravity backup before deleting!
                    with BackupReader(p) as r:
                        m = r.read_manifest()
                        if "manifest_version" not in m:
                            raise ValueError("Not a valid Antigravity backup.")
                    if p.is_file():
                        p.unlink()
                    elif p.is_dir():
                        shutil.rmtree(p)
                    self._send_json({"ok": True})
                    return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

    server = ThreadingHTTPServer(("127.0.0.1", chosen_port), Handler)
    actual_port = int(server.server_address[1])
    url = f"http://127.0.0.1:{actual_port}"
    return server, url, csrf_token


def run_webui(
    paths: AntigravityPaths,
    default_backup_folder: Optional[Path] = None,
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    """Start the local Web UI server and open the browser."""
    server, url, _ = create_server(paths, default_backup_folder, port)
    print(f"\nAntigravity Backup & Restore Studio v{__version__}")
    print(f"  Web UI : {url}")
    print("  Press Ctrl+C to stop\n", flush=True)
    if open_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        server.server_close()
