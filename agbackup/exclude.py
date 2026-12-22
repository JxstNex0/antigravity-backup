"""Smart exclusion presets and pattern matching for project workspace files."""

from __future__ import annotations

import fnmatch
from pathlib import Path
from typing import Iterable, List, Sequence


SMART_EXCLUDES: List[str] = [
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".next",
    ".nuxt",
    ".turbo",
    ".svelte-kit",
    ".parcel-cache",
    ".cache",
    "dist",
    "build",
    "out",
    "target/debug",
    "target/release",
    ".gradle",
    "bin/Debug",
    "bin/Release",
    "obj",
    "*.pyc",
    "*.pyo",
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
]

SAFE_APP_STORAGE_KEYS: List[str] = [
    "projectsOrder",
    "pinnedProjectIds",
    "pinned_conversations_order",
    "projectsGroupBy",
    "projectsFolderSortBy",
    "theme-preset-dark",
    "sidebar_collapsed_sections",
    "sidebar_collapsed_section_headers",
    "auxPaneWidth",
    "comments",
    "new-convo-selected-environments",
    "new-convo-last-selected-project",
    "hubSurfaceBackgroundColor",
    "jetski.seasonalTouches.enabled",
]


def resolve_exclude_patterns(
    preset: str = "smart",
    custom_patterns: Sequence[str] = (),
) -> List[str]:
    """Build effective exclude pattern list from preset + optional custom patterns."""
    patterns: List[str] = []
    if preset == "smart":
        patterns.extend(SMART_EXCLUDES)
    elif preset == "none" or preset == "full":
        patterns = []
    elif preset == "custom":
        patterns = []
    else:
        patterns.extend(SMART_EXCLUDES)

    for pat in custom_patterns:
        clean = pat.strip().replace("\\", "/").strip("/")
        if clean and clean not in patterns:
            patterns.append(clean)
    return patterns


def is_excluded(rel_posix: str, is_dir: bool, patterns: Iterable[str]) -> bool:
    """Return True if a relative POSIX path matches any exclude pattern."""
    if not patterns:
        return False
    norm = rel_posix.strip("/")
    if not norm:
        return False
    parts = norm.split("/")
    name = parts[-1]

    for raw_pat in patterns:
        pat = raw_pat.strip().replace("\\", "/").strip("/")
        if not pat:
            continue
        if "/" in pat:
            # Path segment pattern like `target/debug` or `a/*/b`
            if fnmatch.fnmatch(norm, pat) or fnmatch.fnmatch(norm, pat + "/*"):
                return True
            if is_dir and (norm == pat or norm.endswith("/" + pat)):
                return True
            if ("/" + pat + "/") in ("/" + norm + "/"):
                return True
        else:
            # Single name or wildcard like `node_modules` or `*.pyc`
            if fnmatch.fnmatch(name, pat):
                return True
            if any(fnmatch.fnmatch(p, pat) for p in parts):
                return True
    return False


def walk_filtered_files(
    root_dir: Path,
    patterns: Sequence[str] = (),
) -> List[tuple[Path, str, int]]:
    """Walk `root_dir` skipping excluded directories/files.

    Returns list of `(abs_path, rel_posix_path, size_bytes)`.
    """
    results: List[tuple[Path, str, int]] = []
    if not root_dir.exists() or not root_dir.is_dir():
        return results

    root_resolved = root_dir.resolve()

    def _walk(current: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            try:
                is_symlink = entry.is_symlink()
                is_dir = entry.is_dir() and not is_symlink
            except OSError:
                continue

            if is_excluded(rel, is_dir=is_dir, patterns=patterns):
                continue

            if is_dir:
                _walk(entry, rel)
            elif entry.is_file() or is_symlink:
                try:
                    # Skip broken symlinks or symlinks escaping outside if broken
                    if is_symlink and not entry.exists():
                        continue
                    size = entry.stat().st_size
                except OSError:
                    continue
                results.append((entry, rel, size))

    _walk(root_resolved, "")
    return results
