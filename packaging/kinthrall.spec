# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build specification for Kinthrall (Windows Installer payload)."""

from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
ICON_PATH = ROOT / "packaging" / "kinthrall.ico"

datas = [
    (str(ROOT / "locations.json"), "."),
    (str(ROOT / "conan_recipes.json"), "."),
    (str(ROOT / "dd_poses_catalog.json"), "."),
    (str(ROOT / ".env.example"), "."),
    (str(ROOT / "ModHttp.ini"), "."),
]
if ICON_PATH.exists():
    datas.append((str(ICON_PATH), "."))

hiddenimports = [
    "watchdog.observers.read_directory_changes",
    "watchdog.observers.winapi",
    "httpx",
    "httpcore",
    "h11",
    "anyio",
    "pydantic",
    "dotenv",
]

a = Analysis(
    [str(ROOT / "gui_launcher.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "numpy", "pandas", "matplotlib", "scipy"],
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Kinthrall",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ICON_PATH) if ICON_PATH.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Kinthrall",
)
