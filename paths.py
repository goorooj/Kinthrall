"""Runtime path helpers supporting both source checkouts and PyInstaller builds."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller executable."""
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> Path:
    """Directory holding read-only bundled assets (JSON catalogs, templates)."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_data_dir() -> Path:
    """Writable directory for .env, kin_registry.json, keys, landmarks, ipc/, logs/.

    In source checkouts this is the repository root (preserving existing setups).
    In installed/frozen builds this defaults to ``%APPDATA%\\Kinthrall`` so upgrading
    ``Kinthrall_Setup.exe`` never overwrites user settings, keys, or Kin state.
    """
    override = os.getenv("KINTHRALL_DATA_DIR", "").strip()
    if override:
        p = Path(override).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    if is_frozen():
        appdata = os.getenv("APPDATA") or os.getenv("LOCALAPPDATA")
        base = (Path(appdata) / "Kinthrall") if appdata else (Path.home() / ".kinthrall")
        base.mkdir(parents=True, exist_ok=True)
        return base
    return Path(__file__).resolve().parent


def get_bundled_file(filename: str) -> Path:
    """Return a user override in ``get_data_dir()`` if present, else the bundled asset."""
    data_candidate = get_data_dir() / filename
    if data_candidate.exists():
        return data_candidate
    return get_bundle_dir() / filename
