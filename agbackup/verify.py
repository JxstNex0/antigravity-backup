"""Backup archive reader and integrity verifier (SHA-256 + SQLite PRAGMA integrity_check)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


class BackupReader:
    """Unified read-only interface over both `.agbackup.zip` and folder backups."""

    def __init__(self, backup_path: str | Path) -> None:
        self.path = Path(backup_path).expanduser().resolve()
        if not self.path.exists():
            raise FileNotFoundError(f"Backup nicht gefunden: {self.path}")
        self.is_zip = self.path.is_file()
        self._zf: Optional[zipfile.ZipFile] = None
        if self.is_zip:
            self._zf = zipfile.ZipFile(self.path, "r")
            self._zip_names = set(self._zf.namelist())
        else:
            self._zip_names = set()

    def __enter__(self) -> "BackupReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self._zf is not None:
            self._zf.close()
            self._zf = None

    def exists(self, arc_path: str) -> bool:
        norm = arc_path.replace("\\", "/").lstrip("/")
        if self.is_zip:
            return norm in self._zip_names
        return (self.path / Path(*norm.split("/"))).exists()

    def read_bytes(self, arc_path: str) -> bytes:
        norm = arc_path.replace("\\", "/").lstrip("/")
        if self.is_zip:
            assert self._zf is not None
            return self._zf.read(norm)
        return (self.path / Path(*norm.split("/"))).read_bytes()

    def read_manifest(self) -> Dict[str, Any]:
        if not self.exists("manifest.json"):
            raise ValueError(f"Kein gültiges Antigravity-Backup (manifest.json fehlt): {self.path}")
        return json.loads(self.read_bytes("manifest.json").decode("utf-8"))

    def list_prefix(self, prefix: str) -> List[str]:
        norm = prefix.replace("\\", "/").lstrip("/")
        if norm and not norm.endswith("/"):
            norm += "/"
        if self.is_zip:
            assert self._zf is not None
            return sorted(
                n for n in self._zip_names if n.startswith(norm) and not n.endswith("/")
            )
        base = self.path / Path(*norm.rstrip("/").split("/")) if norm else self.path
        if not base.exists() or not base.is_dir():
            return []
        results: List[str] = []
        for p in base.rglob("*"):
            if p.is_file():
                results.append(p.relative_to(self.path).as_posix())
        return sorted(results)

    def extract_to(self, arc_path: str, dst_path: Path) -> int:
        norm = arc_path.replace("\\", "/").lstrip("/")
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        if self.is_zip:
            assert self._zf is not None
            with self._zf.open(norm, "r") as rf, dst_path.open("wb") as wf:
                while True:
                    chunk = rf.read(1024 * 1024)
                    if not chunk:
                        break
                    wf.write(chunk)
                    written += len(chunk)
        else:
            src = self.path / Path(*norm.split("/"))
            with src.open("rb") as rf, dst_path.open("wb") as wf:
                while True:
                    chunk = rf.read(1024 * 1024)
                    if not chunk:
                        break
                    wf.write(chunk)
                    written += len(chunk)
        return written

    def sha256_of(self, arc_path: str) -> tuple[str, int]:
        norm = arc_path.replace("\\", "/").lstrip("/")
        h = hashlib.sha256()
        size = 0
        if self.is_zip:
            assert self._zf is not None
            with self._zf.open(norm, "r") as rf:
                while True:
                    chunk = rf.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
                    size += len(chunk)
        else:
            src = self.path / Path(*norm.split("/"))
            with src.open("rb") as rf:
                while True:
                    chunk = rf.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
                    size += len(chunk)
        return h.hexdigest(), size


def verify_backup(
    backup_path: str | Path,
    check_sqlite: bool = True,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Verify SHA-256 checksums and SQLite integrity of a backup."""
    errors: List[str] = []
    checked_files = 0
    checked_dbs = 0

    with BackupReader(backup_path) as reader:
        manifest = reader.read_manifest()
        files_map = manifest.get("files") or {}
        total = len(files_map)

        db_arc_paths: List[str] = []

        for idx, (arc_path, meta) in enumerate(files_map.items(), start=1):
            if progress_cb and (idx == 1 or idx % 25 == 0 or idx == total):
                progress_cb(
                    {
                        "phase": "verify_hashes",
                        "message": f"Prüfe Prüfsummen ({idx}/{total})...",
                        "current": idx,
                        "total": total,
                    }
                )
            if not reader.exists(arc_path):
                errors.append(f"Datei fehlt im Backup: {arc_path}")
                continue
            actual_hash, actual_size = reader.sha256_of(arc_path)
            expected_hash = meta.get("sha256", "")
            expected_size = meta.get("size", -1)
            if expected_hash and actual_hash != expected_hash:
                errors.append(
                    f"SHA-256 Abweichung bei {arc_path}: erwartet {expected_hash[:12]}..., erhalten {actual_hash[:12]}..."
                )
            elif expected_size >= 0 and actual_size != expected_size:
                errors.append(
                    f"Größenabweichung bei {arc_path}: erwartet {expected_size}, erhalten {actual_size}"
                )
            checked_files += 1
            if arc_path.endswith(".db"):
                db_arc_paths.append(arc_path)

        if check_sqlite and db_arc_paths:
            with tempfile.TemporaryDirectory(prefix="agb_ver_") as tmp:
                tmp_dir = Path(tmp)
                for idx, arc_db in enumerate(db_arc_paths, start=1):
                    if progress_cb:
                        progress_cb(
                            {
                                "phase": "verify_sqlite",
                                "message": f"Prüfe SQLite-Datenbank ({idx}/{len(db_arc_paths)}): {arc_db}",
                                "current": idx,
                                "total": len(db_arc_paths),
                            }
                        )
                    tmp_db = tmp_dir / f"check_{idx}.db"
                    reader.extract_to(arc_db, tmp_db)
                    try:
                        conn = sqlite3.connect(str(tmp_db))
                        try:
                            res = conn.execute("PRAGMA integrity_check").fetchone()
                            if not res or res[0] != "ok":
                                errors.append(f"SQLite Integritätsfehler in {arc_db}: {res}")
                        finally:
                            conn.close()
                    except sqlite3.Error as exc:
                        errors.append(f"SQLite lesefehler in {arc_db}: {exc}")
                    finally:
                        try:
                            tmp_db.unlink()
                        except OSError:
                            pass
                    checked_dbs += 1

    return {
        "ok": len(errors) == 0,
        "backup_path": str(Path(backup_path).expanduser().resolve()),
        "checked_files": checked_files,
        "checked_databases": checked_dbs,
        "error_count": len(errors),
        "errors": errors,
        "manifest_version": manifest.get("manifest_version"),
        "created_at": manifest.get("created_at"),
    }
