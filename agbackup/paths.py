"""Cross-platform path detection, file:// URI conversion, and process checks."""

from __future__ import annotations

import os
import platform
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse


@dataclass(frozen=True)
class AntigravityPaths:
    """Resolved locations of an Antigravity installation."""

    gemini_dir: Path
    antigravity_dir: Path
    config_dir: Path
    appdata_dir: Optional[Path]

    @property
    def projects_dir(self) -> Path:
        return self.config_dir / "projects"

    @property
    def plugins_config_dir(self) -> Path:
        return self.config_dir / "plugins"

    @property
    def sidecars_config_dir(self) -> Path:
        return self.config_dir / "sidecars"

    @property
    def config_json(self) -> Path:
        return self.config_dir / "config.json"

    @property
    def mcp_config_json(self) -> Path:
        return self.config_dir / "mcp_config.json"

    @property
    def conversations_dir(self) -> Path:
        return self.antigravity_dir / "conversations"

    @property
    def brain_dir(self) -> Path:
        return self.antigravity_dir / "brain"

    @property
    def annotations_dir(self) -> Path:
        return self.antigravity_dir / "annotations"

    @property
    def summaries_db(self) -> Path:
        return self.antigravity_dir / "conversation_summaries.db"

    @property
    def agyhub_summaries_pb(self) -> Path:
        return self.antigravity_dir / "agyhub_summaries_proto.pb"

    @property
    def state_pbtxt(self) -> Path:
        return self.antigravity_dir / "antigravity_state.pbtxt"

    @property
    def plugin_data_dir(self) -> Path:
        return self.antigravity_dir / "plugin_data"

    @property
    def secplugins_dir(self) -> Path:
        return self.antigravity_dir / "secplugins"

    @property
    def sidecar_data_dir(self) -> Path:
        return self.antigravity_dir / "sidecar_data"

    @property
    def scratch_dir(self) -> Path:
        return self.antigravity_dir / "scratch"

    @property
    def tempmedia_dir(self) -> Path:
        return self.brain_dir / "tempmediaStorage"

    @property
    def remote_plugin_sync_state(self) -> Path:
        return self.antigravity_dir / "remote_plugin_sync_state.json"

    @property
    def app_storage_json(self) -> Optional[Path]:
        if self.appdata_dir is None:
            return None
        return self.appdata_dir / "app_storage.json"

    @property
    def lockfile(self) -> Optional[Path]:
        if self.appdata_dir is None:
            return None
        return self.appdata_dir / "lockfile"


def default_appdata_dir() -> Path:
    """Return the OS-standard Electron AppData directory for Antigravity."""
    system = platform.system()
    if system == "Windows":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "Antigravity"
        return Path.home() / "AppData" / "Roaming" / "Antigravity"
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Antigravity"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "Antigravity"
    return Path.home() / ".config" / "Antigravity"


def default_backup_dir() -> Path:
    """Return a user-friendly default directory for storing backups."""
    docs = Path.home() / "Documents"
    if docs.exists():
        return docs / "Antigravity-Backups"
    return Path.home() / "Antigravity-Backups"


def resolve_paths(
    gemini_dir: Optional[str | Path] = None,
    appdata_dir: Optional[str | Path] = None,
) -> AntigravityPaths:
    """Resolve Antigravity installation paths with optional overrides."""
    env_gemini = os.environ.get("ANTIGRAVITY_GEMINI_DIR") or os.environ.get("GEMINI_DIR")
    env_appdata = os.environ.get("ANTIGRAVITY_APPDATA_DIR")

    raw_g = gemini_dir or env_gemini
    raw_a = appdata_dir or env_appdata

    g_dir = Path(raw_g).expanduser().resolve() if raw_g else (Path.home() / ".gemini")
    # Friendly tolerance: if user picks `~/.gemini/antigravity` directly, step up to `~/.gemini`
    if g_dir.name.lower() == "antigravity" and (g_dir.parent / "config").exists():
        g_dir = g_dir.parent

    a_dir = Path(raw_a).expanduser().resolve() if raw_a else default_appdata_dir()
    return AntigravityPaths(
        gemini_dir=g_dir,
        antigravity_dir=g_dir / "antigravity",
        config_dir=g_dir / "config",
        appdata_dir=a_dir,
    )


def inspect_path_health(paths: AntigravityPaths) -> Dict[str, object]:
    """Return existence diagnostics for an Antigravity installation."""
    return {
        "os": platform.system(),
        "gemini_dir": str(paths.gemini_dir),
        "gemini_exists": paths.gemini_dir.exists(),
        "antigravity_dir_exists": paths.antigravity_dir.exists(),
        "config_dir_exists": paths.config_dir.exists(),
        "projects_dir_exists": paths.projects_dir.exists(),
        "conversations_dir_exists": paths.conversations_dir.exists(),
        "summaries_db_exists": paths.summaries_db.exists(),
        "appdata_dir": str(paths.appdata_dir) if paths.appdata_dir else "",
        "appdata_exists": bool(paths.appdata_dir and paths.appdata_dir.exists()),
        "app_storage_exists": bool(paths.app_storage_json and paths.app_storage_json.exists()),
        "default_gemini_dir": str(Path.home() / ".gemini"),
        "default_appdata_dir": str(default_appdata_dir()),
        "detected": paths.antigravity_dir.exists() or paths.config_dir.exists(),
    }


def uri_to_path(uri: str) -> str:
    """Convert a file:// URI (Windows or POSIX) to a native OS path string.

    Handles both encoded (`file:///c%3A/Users/...`) and unencoded
    (`file:///c:/Users/...`) Windows drive colons as well as POSIX paths.
    """
    if not uri:
        return ""
    if not uri.lower().startswith("file://"):
        return uri

    parsed = urlparse(uri)
    raw_path = unquote(parsed.path or "")
    netloc = unquote(parsed.netloc or "")

    # UNC path: file://server/share/path
    if netloc and netloc.lower() != "localhost":
        if platform.system() == "Windows":
            return "\\\\" + netloc + raw_path.replace("/", "\\")
        return "//" + netloc + raw_path

    # Windows drive path: /c:/Users/... or /C:/Users/...
    m = re.match(r"^/([A-Za-z]):(/.*)?$", raw_path)
    if m:
        drive = m.group(1).upper()
        rest = m.group(2) or "/"
        if platform.system() == "Windows":
            return f"{drive}:{rest.replace('/', os.sep)}"
        return f"{drive}:{rest}"

    return raw_path


def path_to_uri(path_str: str, encode_colon: bool = True, lowercase_drive: bool = True) -> str:
    """Convert an OS path string to an Antigravity-compatible file:// URI."""
    if not path_str:
        return ""
    if path_str.lower().startswith("file://"):
        return path_str

    # Normalize Windows drive paths even when called on Linux/macOS (cross-OS tests/migration)
    win_match = re.match(r"^([A-Za-z]):[\\/](.*)$", path_str)
    if win_match:
        drive = win_match.group(1).lower() if lowercase_drive else win_match.group(1).upper()
        rest = win_match.group(2).replace("\\", "/")
        encoded_rest = "/".join(quote(seg, safe="-_.~") for seg in rest.split("/"))
        colon = "%3A" if encode_colon else ":"
        return f"file:///{drive}{colon}/{encoded_rest}" if encoded_rest else f"file:///{drive}{colon}/"

    # UNC path \\server\share\...
    if path_str.startswith("\\\\"):
        parts = path_str.lstrip("\\").replace("\\", "/")
        encoded = "/".join(quote(seg, safe="-_.~") for seg in parts.split("/"))
        return f"file://{encoded}"

    # POSIX absolute path
    norm = path_str.replace("\\", "/")
    if not norm.startswith("/"):
        norm = "/" + norm
    encoded = "/".join(quote(seg, safe="-_.~") for seg in norm.split("/"))
    return f"file://{encoded}"


def build_uri_replacements(old_path: str, new_path: str) -> List[Tuple[str, str]]:
    """Generate ordered (old, new) string replacement pairs covering all URI & path variants.

    Covers:
    - `file:///c%3A/...` (lowercase & uppercase drive)
    - `file:///c:/...` (lowercase & uppercase drive)
    - raw OS path with `/` and `\\`
    """
    if not old_path or not new_path:
        return []
    old_clean = old_path.rstrip("/\\")
    new_clean = new_path.rstrip("/\\")
    if old_clean == new_clean:
        return []

    pairs: List[Tuple[str, str]] = []
    seen = set()

    def add(a: str, b: str) -> None:
        if a and a != b and (a, b) not in seen:
            seen.add((a, b))
            pairs.append((a, b))

    # Percent-encoded colon variants (lowercase & uppercase drive)
    add(path_to_uri(old_clean, encode_colon=True, lowercase_drive=True),
        path_to_uri(new_clean, encode_colon=True, lowercase_drive=True))
    add(path_to_uri(old_clean, encode_colon=True, lowercase_drive=False),
        path_to_uri(new_clean, encode_colon=True, lowercase_drive=True))
    # Also lowercase %3a just in case
    add(path_to_uri(old_clean, encode_colon=True, lowercase_drive=True).replace("%3A", "%3a"),
        path_to_uri(new_clean, encode_colon=True, lowercase_drive=True))

    # Unencoded colon variants
    add(path_to_uri(old_clean, encode_colon=False, lowercase_drive=True),
        path_to_uri(new_clean, encode_colon=False, lowercase_drive=True))
    add(path_to_uri(old_clean, encode_colon=False, lowercase_drive=False),
        path_to_uri(new_clean, encode_colon=False, lowercase_drive=True))

    # Plain path variants (forward slash & backslash)
    old_fwd = old_clean.replace("\\", "/")
    new_fwd = new_clean.replace("\\", "/")
    add(old_fwd, new_fwd)
    add(old_clean.replace("/", "\\"), new_clean.replace("/", "\\"))

    # Longest matches first so prefixes don't partially match
    pairs.sort(key=lambda kv: len(kv[0]), reverse=True)
    return pairs


def suggest_remapped_path(original_path: str, original_home: str = "") -> str:
    """Suggest a sensible local target path when restoring across machines/users."""
    if not original_path:
        return ""
    # If original path already exists or belongs to current home, keep as-is
    cur_home = str(Path.home())
    if original_home and original_home != cur_home:
        old_h_norm = original_home.rstrip("/\\").replace("\\", "/")
        orig_norm = original_path.replace("\\", "/")
        if orig_norm.lower().startswith(old_h_norm.lower() + "/") or orig_norm.lower() == old_h_norm.lower():
            rel = orig_norm[len(old_h_norm):].lstrip("/")
            return str(Path(cur_home) / Path(*rel.split("/"))) if rel else cur_home
    return original_path


def detect_antigravity_running(paths: Optional[AntigravityPaths] = None) -> Dict[str, object]:
    """Detect whether Antigravity desktop app or language server is currently running."""
    running = False
    details: List[str] = []

    system = platform.system()
    try:
        if system == "Windows":
            res = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for line in res.stdout.splitlines():
                low = line.lower()
                if "antigravity" in low or "language_server_windows" in low:
                    proc_name = line.split(",")[0].strip('"')
                    if proc_name not in details:
                        details.append(proc_name)
                    running = True
        else:
            res = subprocess.run(
                ["ps", "-eo", "comm"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            for line in res.stdout.splitlines():
                low = line.strip().lower()
                if "antigravity" in low or "language_server" in low:
                    if line.strip() not in details:
                        details.append(line.strip())
                    running = True
    except Exception:
        pass

    # Fallback check on lockfile existence
    if not running and paths and paths.lockfile and paths.lockfile.exists():
        # Note: Electron lockfile can remain after crash, so note as hint only
        pass

    return {
        "running": running,
        "processes": details,
    }


def format_bytes(num_bytes: int) -> str:
    """Format byte size into human-readable string."""
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{int(num_bytes)} B"
