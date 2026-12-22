#!/usr/bin/env python3
"""Entry point for Universal Antigravity Backup & Restore Tool."""

import sys
from pathlib import Path

# Ensure package import works regardless of current working directory
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from agbackup.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
