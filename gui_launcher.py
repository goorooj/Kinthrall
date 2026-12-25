"""Kinthrall Desktop Launcher & Control Panel for Windows.

Provides a zero-terminal, point-and-click interface for configuring the
ConanKindroidBridge Python middleware, auto-patching Conan Exiles' ModHttp.ini,
and starting/stopping the localhost bridge with live logs and status.

CLI flags:
  --autostart   Automatically start the bridge on window launch.
  --headless    Run without GUI (for Windows Server / Task Scheduler).
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import logging
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import webbrowser
from pathlib import Path
from typing import Any, Callable

import httpx

from config import BridgeConfig, configure_logging
from main import run_service
from modhttp_helper import (
    ConanTarget,
    discover_conan_targets,
    ensure_env_file,
    is_modhttp_configured,
    patch_modhttp_ini,
    read_env_values,
    resolve_modhttp_path_from_folder,
    write_env_values,
)
from paths import get_bundle_dir, get_data_dir

APP_VERSION = "0.4.10"
GITHUB_REPO = "goorooj/Kinthrall"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_WEB = f"https://github.com/{GITHUB_REPO}/releases"


@dataclass(frozen=True, slots=True)
class UpdateInfo:
    """Metadata for a newer Kinthrall GitHub release."""

    latest_version: str
    tag_name: str
    html_url: str
    installer_url: str = ""
    installer_name: str = ""
    release_notes: str = ""


def parse_version_tuple(version_str: str) -> tuple[int, ...]:
    """Parse a semantic version string like 'v0.4.10' or '0.4.9' into an int tuple."""
    cleaned = str(version_str or "").strip().lstrip("vV")
    nums = [int(p) for p in re.findall(r"\d+", cleaned)[:4]]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    """Return True if *latest* is strictly newer than *current*."""
    a = parse_version_tuple(latest)
    b = parse_version_tuple(current)
    width = max(len(a), len(b))
    a_pad = a + (0,) * (width - len(a))
    b_pad = b + (0,) * (width - len(b))
    return a_pad > b_pad


def parse_github_release_payload(
    data: dict[str, Any],
    current_version: str = APP_VERSION,
) -> UpdateInfo | None:
    """Extract ``UpdateInfo`` from a GitHub Releases API JSON payload if newer."""
    if not isinstance(data, dict):
        return None
    if data.get("draft") or data.get("prerelease"):
        return None
    tag = str(data.get("tag_name") or data.get("name") or "").strip()
    if not tag or not is_newer_version(tag, current_version):
        return None

    html_url = str(data.get("html_url") or GITHUB_RELEASES_WEB).strip()
    if not html_url.startswith("https://"):
        html_url = GITHUB_RELEASES_WEB

    installer_url = ""
    installer_name = ""
    for asset in data.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        aname = str(asset.get("name") or "").strip()
        aurl = str(asset.get("browser_download_url") or "").strip()
        if aname.lower().endswith(".exe") and "setup" in aname.lower() and aurl.startswith("https://"):
            installer_url = aurl
            installer_name = aname
            break

    notes_raw = str(data.get("body") or "").strip()
    if len(notes_raw) > 550:
        notes_raw = notes_raw[:547].rstrip() + "..."

    return UpdateInfo(
        latest_version=tag.lstrip("vV"),
        tag_name=tag,
        html_url=html_url,
        installer_url=installer_url,
        installer_name=installer_name,
        release_notes=notes_raw,
    )


def check_for_github_update(
    current_version: str = APP_VERSION,
    *,
    timeout: float = 8.0,
) -> UpdateInfo | None:
    """Query GitHub Releases API for a newer Kinthrall version."""
    resp = httpx.get(
        GITHUB_RELEASES_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Kinthrall/{current_version}",
        },
        timeout=timeout,
        follow_redirects=True,
    )
    resp.raise_for_status()
    return parse_github_release_payload(resp.json(), current_version=current_version)


def download_installer(
    url: str,
    version_label: str,
    *,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Download *url* into Windows %TEMP% atomically and return the local .exe path."""
    if not url.startswith("https://"):
        raise ValueError("Refusing non-HTTPS installer URL.")
    safe_ver = re.sub(r"[^0-9A-Za-z._-]+", "_", version_label.strip()) or "latest"
    dst = Path(tempfile.gettempdir()) / f"Kinthrall_Setup_{safe_ver}.exe"
    tmp = dst.with_suffix(".exe.part")
    with httpx.stream(
        "GET",
        url,
        headers={"User-Agent": f"Kinthrall/{APP_VERSION}"},
        timeout=60.0,
        follow_redirects=True,
    ) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length") or 0)
        done = 0
        with tmp.open("wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=65536):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                if on_progress is not None:
                    on_progress(done, total)
    if dst.exists():
        try:
            dst.unlink()
        except OSError:
            pass
    tmp.replace(dst)
    return dst


class _TkQueueLogHandler(logging.Handler):
    """Thread-safe log handler forwarding formatted records to the Tkinter UI."""

    def __init__(self, log_queue: queue.Queue[str]) -> None:
        super().__init__()
        self._queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._queue.put_nowait(msg)
        except Exception:
            pass


def _open_folder_in_explorer(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        webbrowser.open(path.as_uri())


def _run_headless() -> int:
    env_path = ensure_env_file()
    config = BridgeConfig.from_env(env_file=env_path, override_env=True)
    configure_logging(config.log_dir, config.log_level)
    try:
        asyncio.run(run_service(config))
        return 0
    except KeyboardInterrupt:
        return 0


def run_gui(*, autostart: bool = False) -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    data_dir = get_data_dir()
    env_path = ensure_env_file(data_dir / ".env")
    env_vals = read_env_values(env_path)

    root = tk.Tk()
    root.title(f"Kinthrall — Kindroid Bridge for Conan Exiles (v{APP_VERSION})")
    root.geometry("900x690")
    root.minsize(780, 580)

    # Set window icon if bundled
    icon_path = get_bundle_dir() / "kinthrall.ico"
    if icon_path.exists():
        try:
            root.iconbitmap(default=str(icon_path))
        except Exception:
            pass

    # Clean modern styling
    style = ttk.Style(root)
    for preferred in ("vista", "clam", "default"):
        if preferred in style.theme_names():
            style.theme_use(preferred)
            break

    bg_header = "#1c222d"
    fg_header = "#f0f4f8"
    accent_green = "#2e8b57"
    accent_red = "#c0392b"

    # Runtime bridge state
    log_queue: queue.Queue[str] = queue.Queue(maxsize=2000)
    bridge_thread: threading.Thread | None = None
    bridge_loop: asyncio.AbstractEventLoop | None = None
    bridge_stop_event: asyncio.Event | None = None
    engine_ref: dict[str, Any] = {"engine": None}
    is_running = False
    detected_targets: list[ConanTarget] = []

    # ------------------------------------------------------------------
    # Header bar
    # ------------------------------------------------------------------
    header = tk.Frame(root, bg=bg_header, padx=14, pady=10)
    header.pack(fill="x")

    title_col = tk.Frame(header, bg=bg_header)
    title_col.pack(side="left", fill="x", expand=True)

    tk.Label(
        title_col,
        text=f"Kinthrall Bridge  v{APP_VERSION}",
        bg=bg_header,
        fg=fg_header,
        font=("Segoe UI", 14, "bold"),
        anchor="w",
    ).pack(anchor="w")

    status_var = tk.StringVar(value="● Stopped — Click 'Start Bridge' before launching Conan Exiles")
    status_lbl = tk.Label(
        title_col,
        textvariable=status_var,
        bg=bg_header,
        fg="#f6c945",
        font=("Segoe UI", 9),
        anchor="w",
    )
    status_lbl.pack(anchor="w", pady=(2, 0))

    stats_var = tk.StringVar(value=f"Data folder: {data_dir}")
    tk.Label(
        title_col,
        textvariable=stats_var,
        bg=bg_header,
        fg="#a6b3c6",
        font=("Segoe UI", 8),
        anchor="w",
    ).pack(anchor="w")

    btn_col = tk.Frame(header, bg=bg_header)
    btn_col.pack(side="right")

    start_btn = tk.Button(
        btn_col,
        text="▶  Start Bridge",
        bg=accent_green,
        fg="white",
        activebackground="#257347",
        activeforeground="white",
        font=("Segoe UI", 10, "bold"),
        padx=16,
        pady=7,
        relief="flat",
        cursor="hand2",
    )
    start_btn.pack(side="left", padx=(0, 8))

    ttk.Button(
        btn_col,
        text="Open Data Folder",
        command=lambda: _open_folder_in_explorer(data_dir),
    ).pack(side="left", padx=3)

    ttk.Button(
        btn_col,
        text="Health Page",
        command=lambda: webbrowser.open(
            f"http://{host_var.get().strip() or '127.0.0.1'}:{port_var.get().strip() or '8765'}/health"
        ),
    ).pack(side="left", padx=3)

    update_btn_var = tk.StringVar(value="Check Updates")
    update_btn = ttk.Button(btn_col, textvariable=update_btn_var)
    update_btn.pack(side="left", padx=3)

    # ------------------------------------------------------------------
    # Notebook tabs
    # ------------------------------------------------------------------
    main_pane = ttk.PanedWindow(root, orient="vertical")
    main_pane.pack(fill="both", expand=True, padx=10, pady=(8, 10))

    top_frame = ttk.Frame(main_pane)
    notebook = ttk.Notebook(top_frame)
    notebook.pack(fill="both", expand=True)

    # Shared Tkinter variables loaded from .env
    api_key_var = tk.StringVar(value=env_vals.get("KINDROID_API_KEY", ""))
    show_key_var = tk.BooleanVar(value=False)

    host_var = tk.StringVar(value=env_vals.get("HTTP_BRIDGE_HOST", "127.0.0.1"))
    port_var = tk.StringVar(value=env_vals.get("HTTP_BRIDGE_PORT", "8765"))
    slots_var = tk.StringVar(value=env_vals.get("THRALL_INVENTORY_SLOTS", "20"))
    hb_var = tk.StringVar(value=env_vals.get("HEARTBEAT_INTERVAL_SEC", "900"))
    max_turns_var = tk.StringVar(value=env_vals.get("KIN_CHAT_MAX_TURNS", "2"))

    gather_var = tk.BooleanVar(
        value=env_vals.get("ALLOW_THRALL_GATHERING", "true").lower() in ("1", "true", "yes", "on")
    )
    craft_var = tk.BooleanVar(
        value=env_vals.get("ALLOW_THRALL_CRAFTING", "true").lower() in ("1", "true", "yes", "on")
    )
    pose_snap_var = tk.BooleanVar(
        value=env_vals.get("ALLOW_FURNITURE_POSE_SNAP", "true").lower() in ("1", "true", "yes", "on")
    )
    task_cb_var = tk.BooleanVar(
        value=env_vals.get("ENABLE_AUTONOMOUS_TASK_CALLBACKS", "true").lower() in ("1", "true", "yes", "on")
    )
    name_dir_var = tk.BooleanVar(
        value=env_vals.get("NAME_DIRECTED_CHAT", "true").lower() in ("1", "true", "yes", "on")
    )

    sw_provider_var = tk.StringVar(value=env_vals.get("SONGWEAVER_PROVIDER", "auto"))
    sw_key_var = tk.StringVar(
        value=env_vals.get("SONGWEAVER_API_KEY", "") or env_vals.get("GEMINI_API_KEY", "")
    )
    sw_show_key_var = tk.BooleanVar(value=False)
    sw_model_var = tk.StringVar(
        value=env_vals.get("SONGWEAVER_MODEL", "") or env_vals.get("GEMINI_MODEL", "")
    )
    sw_url_var = tk.StringVar(value=env_vals.get("SONGWEAVER_API_URL", ""))
    sw_items_var = tk.BooleanVar(
        value=env_vals.get("SONGWEAVER_ALLOW_ITEMS", "true").lower() in ("1", "true", "yes", "on")
    )
    sw_tp_var = tk.BooleanVar(
        value=env_vals.get("SONGWEAVER_ALLOW_TELEPORT", "true").lower() in ("1", "true", "yes", "on")
    )
    sw_lute_var = tk.BooleanVar(
        value=env_vals.get("SONGWEAVER_REQUIRE_PLAYER_LUTE", "false").lower() in ("1", "true", "yes", "on")
    )

    # ---- TAB 1: Quick Setup ----
    tab_setup = ttk.Frame(notebook, padding=12)
    notebook.add(tab_setup, text="  Quick Setup  ")

    # Card 1: Kindroid API Key
    f_key = ttk.LabelFrame(tab_setup, text="Step 1 — Kindroid API Key (Fallback for 24/7 Mode)", padding=10)
    f_key.pack(fill="x", pady=(0, 10))

    key_row = ttk.Frame(f_key)
    key_row.pack(fill="x")
    ttk.Label(key_row, text="Kindroid API Key:", width=18).pack(side="left")
    api_key_entry = ttk.Entry(key_row, textvariable=api_key_var, show="•", width=48)
    api_key_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

    def _toggle_api_key() -> None:
        api_key_entry.configure(show="" if show_key_var.get() else "•")

    ttk.Checkbutton(key_row, text="Show", variable=show_key_var, command=_toggle_api_key).pack(side="left", padx=(0, 8))
    save_btn_1 = ttk.Button(key_row, text="Save Settings")
    save_btn_1.pack(side="left")

    ttk.Label(
        f_key,
        text="Optional if players enter their own Kindroid API key in-game (hold E on thrall -> Connect Kindroid). "
        "Find your key in Kindroid App -> Settings -> General / API (starts with kn_).",
        foreground="#555555",
        wraplength=820,
    ).pack(anchor="w", pady=(6, 0))

    # Card 2: ModHttp.ini Auto-Patcher
    f_http = ttk.LabelFrame(
        tab_setup,
        text="Step 2 — Whitelist Local Bridge in Conan Exiles (ModHttp.ini — Run Once)",
        padding=10,
    )
    f_http.pack(fill="x", pady=(0, 10))

    target_var = tk.StringVar(value="")
    target_combo = ttk.Combobox(f_http, textvariable=target_var, state="readonly", width=72)
    target_combo.pack(fill="x", pady=(0, 6))

    http_btn_row = ttk.Frame(f_http)
    http_btn_row.pack(fill="x")

    modhttp_status_var = tk.StringVar(value="Scanning for Conan Exiles installations...")
    modhttp_status_lbl = ttk.Label(http_btn_row, textvariable=modhttp_status_var)
    modhttp_status_lbl.pack(side="left", fill="x", expand=True)

    def _refresh_target_status(*_args: Any) -> None:
        idx = target_combo.current()
        if idx < 0 or idx >= len(detected_targets):
            modhttp_status_var.set("No Conan folder selected yet — click 'Browse Folder...' to pick one.")
            return
        tgt = detected_targets[idx]
        h = host_var.get().strip() or "127.0.0.1"
        try:
            p = int(port_var.get().strip() or "8765")
        except ValueError:
            p = 8765
        if is_modhttp_configured(tgt.ini_path, h, p):
            modhttp_status_var.set(f"✓ Ready! ModHttp.ini is configured ({tgt.ini_path})")
        else:
            modhttp_status_var.set(f"⚠ Needs 1-click patch: {tgt.ini_path}")

    def _scan_conan_installs() -> None:
        nonlocal detected_targets
        detected_targets = discover_conan_targets()
        labels = [t.label for t in detected_targets]
        target_combo["values"] = labels
        if labels:
            target_combo.current(0)
        else:
            target_var.set("")
        _refresh_target_status()

    def _browse_conan_folder() -> None:
        chosen = filedialog.askdirectory(
            title="Select your Conan Exiles or Dedicated Server folder (or Saved/Config/Windows[Server])"
        )
        if not chosen:
            return
        tgt = resolve_modhttp_path_from_folder(Path(chosen))
        if tgt is None:
            return
        detected_targets.insert(0, tgt)
        target_combo["values"] = [t.label for t in detected_targets]
        target_combo.current(0)
        _refresh_target_status()

    def _patch_selected_modhttp() -> None:
        idx = target_combo.current()
        if idx < 0 or idx >= len(detected_targets):
            messagebox.showwarning(
                "No Folder Selected",
                "Please select a detected Conan Exiles folder or click 'Browse Folder...' first.",
            )
            return
        tgt = detected_targets[idx]
        h = host_var.get().strip() or "127.0.0.1"
        try:
            p = int(port_var.get().strip() or "8765")
        except ValueError:
            p = 8765
        try:
            changed, msg = patch_modhttp_ini(tgt.ini_path, h, p)
            _refresh_target_status()
            _append_log(f"[Setup] {msg}")
            if changed:
                messagebox.showinfo(
                    "ModHttp.ini Patched!",
                    f"Success!\n\n{msg}\n\nRestart Conan Exiles (if it is currently running) so it reads the updated ModHttp.ini.",
                )
            else:
                messagebox.showinfo("Already Configured", msg)
        except OSError as exc:
            messagebox.showerror(
                "Permission Error",
                f"Could not write {tgt.ini_path}:\n{exc}\n\nIf Conan is installed in a protected folder, right-click Kinthrall -> Run as Administrator once.",
            )

    target_combo.bind("<<ComboboxSelected>>", _refresh_target_status)

    ttk.Button(http_btn_row, text="Rescan", command=_scan_conan_installs).pack(side="right", padx=(4, 0))
    ttk.Button(http_btn_row, text="Browse Folder...", command=_browse_conan_folder).pack(side="right", padx=(4, 0))
    ttk.Button(http_btn_row, text="Patch ModHttp.ini (1-Click)", command=_patch_selected_modhttp).pack(
        side="right", padx=(4, 0)
    )

    # Quick tips card
    f_tips = ttk.LabelFrame(tab_setup, text="Step 3 — Play!", padding=10)
    f_tips.pack(fill="x")
    ttk.Label(
        f_tips,
        text="1. Click 'Start Bridge' at the top right (wait for 'Running on http://127.0.0.1:8765').\n"
        "2. Launch Conan Exiles Enhanced (with Steam Workshop mod 3853517294 enabled).\n"
        "3. In-game, hold E on any owned thrall -> Connect Kindroid -> talk in Local Chat! "
        "Save personal spots anytime with '!landmark Home' or '!landmark Iron Mine'.",
        justify="left",
    ).pack(anchor="w")

    # ---- TAB 2: Gameplay Settings ----
    tab_game = ttk.Frame(notebook, padding=12)
    notebook.add(tab_game, text="  Gameplay & Server  ")

    grid_g = ttk.Frame(tab_game)
    grid_g.pack(fill="x", pady=(0, 10))

    ttk.Label(grid_g, text="Linked Thrall Backpack Slots (0 = vanilla 5):").grid(row=0, column=0, sticky="w", pady=4)
    ttk.Spinbox(grid_g, from_=0, to=50, textvariable=slots_var, width=8).grid(row=0, column=1, sticky="w", padx=10)

    ttk.Label(grid_g, text="Bridge Host / Port:").grid(row=1, column=0, sticky="w", pady=4)
    hp_f = ttk.Frame(grid_g)
    hp_f.grid(row=1, column=1, sticky="w", padx=10)
    ttk.Entry(hp_f, textvariable=host_var, width=14).pack(side="left")
    ttk.Label(hp_f, text=" : ").pack(side="left")
    ttk.Entry(hp_f, textvariable=port_var, width=7).pack(side="left")

    ttk.Label(grid_g, text="Idle Heartbeat Interval (seconds):").grid(row=2, column=0, sticky="w", pady=4)
    ttk.Entry(grid_g, textvariable=hb_var, width=10).grid(row=2, column=1, sticky="w", padx=10)

    ttk.Label(grid_g, text="Kin-to-Kin Max Back-and-Forth Turns:").grid(row=3, column=0, sticky="w", pady=4)
    ttk.Spinbox(grid_g, from_=0, to=10, textvariable=max_turns_var, width=8).grid(row=3, column=1, sticky="w", padx=10)

    ttk.Checkbutton(
        tab_game,
        text="Allow Native Resource Gathering ([GATHER] — trees, rocks, ore, bushes)",
        variable=gather_var,
    ).pack(anchor="w", pady=3)
    ttk.Checkbutton(
        tab_game,
        text="Allow Workstation Crafting, Container Peek & Storage ([CRAFT], [STORE], [TAKE])",
        variable=craft_var,
    ).pack(anchor="w", pady=3)
    ttk.Checkbutton(
        tab_game,
        text="Allow Smart Walk-to-Furniture / Bed / Device Pose Snapping",
        variable=pose_snap_var,
    ).pack(anchor="w", pady=3)
    ttk.Checkbutton(
        tab_game,
        text="Allow Autonomous Task Callbacks (continue after ARRIVED / GATHER_COMPLETE)",
        variable=task_cb_var,
    ).pack(anchor="w", pady=3)
    ttk.Checkbutton(
        tab_game,
        text="Name-Directed Local Chat (addressing 'Clara, ...' stops other nearby Kins talking over her)",
        variable=name_dir_var,
    ).pack(anchor="w", pady=3)

    save_btn_2 = ttk.Button(tab_game, text="Save Gameplay Settings")
    save_btn_2.pack(anchor="w", pady=(10, 0))

    # ---- TAB 3: Optional Songweaver Addon ----
    tab_sw = ttk.Frame(notebook, padding=12)
    notebook.add(tab_sw, text="  Songweaver Addon (Optional)  ")

    ttk.Label(
        tab_sw,
        text="Only needed if you also installed the optional Kinthrall - Songweaver Addon (Workshop 3857742104). "
        "Uses zero Kindroid quota (works free with OpenRouter: provider=openrouter, model=openrouter/free).",
        wraplength=820,
        foreground="#555555",
    ).pack(anchor="w", pady=(0, 10))

    grid_s = ttk.Frame(tab_sw)
    grid_s.pack(fill="x")

    ttk.Label(grid_s, text="AI Provider:", width=18).grid(row=0, column=0, sticky="w", pady=4)
    ttk.Combobox(
        grid_s,
        textvariable=sw_provider_var,
        values=("auto", "openrouter", "gemini", "openai", "groq", "ollama"),
        state="readonly",
        width=22,
    ).grid(row=0, column=1, sticky="w", padx=6)

    ttk.Label(grid_s, text="API Key:", width=18).grid(row=1, column=0, sticky="w", pady=4)
    sw_key_f = ttk.Frame(grid_s)
    sw_key_f.grid(row=1, column=1, sticky="ew", padx=6)
    sw_key_entry = ttk.Entry(sw_key_f, textvariable=sw_key_var, show="•", width=44)
    sw_key_entry.pack(side="left", fill="x", expand=True)

    def _toggle_sw_key() -> None:
        sw_key_entry.configure(show="" if sw_show_key_var.get() else "•")

    ttk.Checkbutton(sw_key_f, text="Show", variable=sw_show_key_var, command=_toggle_sw_key).pack(side="left", padx=6)

    ttk.Label(grid_s, text="Model:", width=18).grid(row=2, column=0, sticky="w", pady=4)
    ttk.Entry(grid_s, textvariable=sw_model_var, width=44).grid(row=2, column=1, sticky="w", padx=6)

    ttk.Label(grid_s, text="Custom API URL:", width=18).grid(row=3, column=0, sticky="w", pady=4)
    ttk.Entry(grid_s, textvariable=sw_url_var, width=44).grid(row=3, column=1, sticky="w", padx=6)

    ttk.Checkbutton(tab_sw, text="Allow conjuring vanilla items", variable=sw_items_var).pack(anchor="w", pady=(8, 2))
    ttk.Checkbutton(tab_sw, text="Allow party teleportation to landmarks", variable=sw_tp_var).pack(anchor="w", pady=2)
    ttk.Checkbutton(tab_sw, text="Require players to carry a Lute / Resonance Stone for !sing", variable=sw_lute_var).pack(
        anchor="w", pady=2
    )

    save_btn_3 = ttk.Button(tab_sw, text="Save Songweaver Settings")
    save_btn_3.pack(anchor="w", pady=(10, 0))

    main_pane.add(top_frame, weight=3)

    # ------------------------------------------------------------------
    # Live Log Panel (always visible at bottom)
    # ------------------------------------------------------------------
    log_frame = ttk.LabelFrame(main_pane, text="Live Bridge Log", padding=6)
    log_toolbar = ttk.Frame(log_frame)
    log_toolbar.pack(fill="x", pady=(0, 4))

    log_box = scrolledtext.ScrolledText(
        log_frame,
        height=11,
        font=("Consolas", 9),
        bg="#12161e",
        fg="#dce4ee",
        insertbackground="white",
        state="disabled",
        wrap="word",
    )
    log_box.pack(fill="both", expand=True)

    def _append_log(line: str) -> None:
        log_box.configure(state="normal")
        log_box.insert("end", line + "\n")
        # Cap scrollback to ~1200 lines so long sessions stay snappy
        line_count = int(log_box.index("end-1c").split(".")[0])
        if line_count > 1200:
            log_box.delete("1.0", f"{line_count - 1000}.0")
        log_box.see("end")
        log_box.configure(state="disabled")

    def _copy_logs() -> None:
        text = log_box.get("1.0", "end-1c")
        root.clipboard_clear()
        root.clipboard_append(text)
        _append_log("[GUI] Copied bridge logs to clipboard.")

    def _clear_logs() -> None:
        log_box.configure(state="normal")
        log_box.delete("1.0", "end")
        log_box.configure(state="disabled")

    ttk.Button(log_toolbar, text="Copy Logs", command=_copy_logs).pack(side="right", padx=(4, 0))
    ttk.Button(log_toolbar, text="Clear", command=_clear_logs).pack(side="right")
    ttk.Label(
        log_toolbar,
        text="Tip: Start the bridge here, then start Conan Exiles. Keep this window open while playing.",
        foreground="#555555",
    ).pack(side="left")

    main_pane.add(log_frame, weight=2)

    # ------------------------------------------------------------------
    # Save .env settings
    # ------------------------------------------------------------------
    def _save_settings(*, show_popup: bool = True) -> bool:
        try:
            int(port_var.get().strip() or "8765")
            int(slots_var.get().strip() or "20")
            float(hb_var.get().strip() or "900")
            int(max_turns_var.get().strip() or "2")
        except ValueError:
            messagebox.showerror("Invalid Number", "Port, Backpack Slots, Heartbeat, and Max Turns must be valid numbers.")
            return False

        updates = {
            "KINDROID_API_KEY": api_key_var.get().strip(),
            "HTTP_BRIDGE_ENABLED": "true",
            "HTTP_BRIDGE_HOST": host_var.get().strip() or "127.0.0.1",
            "HTTP_BRIDGE_PORT": port_var.get().strip() or "8765",
            "THRALL_INVENTORY_SLOTS": slots_var.get().strip() or "20",
            "HEARTBEAT_INTERVAL_SEC": hb_var.get().strip() or "900",
            "KIN_CHAT_MAX_TURNS": max_turns_var.get().strip() or "2",
            "ALLOW_THRALL_GATHERING": "true" if gather_var.get() else "false",
            "ALLOW_THRALL_CRAFTING": "true" if craft_var.get() else "false",
            "ALLOW_FURNITURE_POSE_SNAP": "true" if pose_snap_var.get() else "false",
            "ENABLE_AUTONOMOUS_TASK_CALLBACKS": "true" if task_cb_var.get() else "false",
            "NAME_DIRECTED_CHAT": "true" if name_dir_var.get() else "false",
            "SONGWEAVER_PROVIDER": sw_provider_var.get().strip() or "auto",
            "SONGWEAVER_API_KEY": sw_key_var.get().strip(),
            "SONGWEAVER_MODEL": sw_model_var.get().strip(),
            "SONGWEAVER_API_URL": sw_url_var.get().strip(),
            "SONGWEAVER_ALLOW_ITEMS": "true" if sw_items_var.get() else "false",
            "SONGWEAVER_ALLOW_TELEPORT": "true" if sw_tp_var.get() else "false",
            "SONGWEAVER_REQUIRE_PLAYER_LUTE": "true" if sw_lute_var.get() else "false",
        }
        write_env_values(updates, env_path)
        _append_log(f"[GUI] Saved settings to {env_path}")
        _refresh_target_status()
        if show_popup:
            extra = "\n\nClick 'Stop Bridge' then 'Start Bridge' to apply changes." if is_running else ""
            messagebox.showinfo("Settings Saved", f"Settings saved cleanly to:\n{env_path}{extra}")
        return True

    save_btn_1.configure(command=_save_settings)
    save_btn_2.configure(command=_save_settings)
    save_btn_3.configure(command=_save_settings)

    # ------------------------------------------------------------------
    # Start / Stop Bridge lifecycle in background thread
    # ------------------------------------------------------------------
    def _set_running_ui(running: bool) -> None:
        nonlocal is_running
        is_running = running
        if running:
            h = host_var.get().strip() or "127.0.0.1"
            p = port_var.get().strip() or "8765"
            start_btn.configure(text="■  Stop Bridge", bg=accent_red, activebackground="#a93226")
            status_var.set(f"● Running — Listening on http://{h}:{p}")
            status_lbl.configure(fg="#5ef29d")
        else:
            start_btn.configure(text="▶  Start Bridge", bg=accent_green, activebackground="#257347")
            status_var.set("● Stopped — Click 'Start Bridge' before launching Conan Exiles")
            status_lbl.configure(fg="#f6c945")
            engine_ref["engine"] = None

    def _bridge_worker(cfg: BridgeConfig) -> None:
        nonlocal bridge_loop, bridge_stop_event
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_ev = asyncio.Event()
        bridge_loop = loop
        bridge_stop_event = stop_ev
        try:
            loop.run_until_complete(
                run_service(
                    cfg,
                    external_stop_event=stop_ev,
                    on_ready=lambda eng: engine_ref.__setitem__("engine", eng),
                )
            )
        except Exception as exc:
            log_queue.put_nowait(f"[ERROR] Bridge stopped with error: {exc}")
        finally:
            try:
                loop.close()
            except Exception:
                pass
            bridge_loop = None
            bridge_stop_event = None
            engine_ref["engine"] = None
            root.after(0, lambda: _set_running_ui(False))

    def _start_bridge() -> None:
        nonlocal bridge_thread
        if is_running:
            return
        if not _save_settings(show_popup=False):
            return
        cfg = BridgeConfig.from_env(env_file=env_path, override_env=True)
        gui_handler = _TkQueueLogHandler(log_queue)
        configure_logging(cfg.log_dir, cfg.log_level, extra_handlers=[gui_handler])
        _set_running_ui(True)
        bridge_thread = threading.Thread(target=_bridge_worker, args=(cfg,), daemon=True, name="KinthrallBridge")
        bridge_thread.start()

    def _stop_bridge() -> None:
        if not is_running:
            return
        status_var.set("● Stopping bridge cleanly...")
        if bridge_loop is not None and bridge_stop_event is not None:
            try:
                bridge_loop.call_soon_threadsafe(bridge_stop_event.set)
            except Exception:
                pass

    def _toggle_bridge() -> None:
        if is_running:
            _stop_bridge()
        else:
            _start_bridge()

    start_btn.configure(command=_toggle_bridge)

    # ------------------------------------------------------------------
    # Self-update checker & 1-click installer download
    # ------------------------------------------------------------------
    update_state: dict[str, Any] = {"busy": False, "available": None}

    def _download_and_run_update(info: UpdateInfo) -> None:
        if update_state["busy"]:
            return
        update_state["busy"] = True
        update_btn.configure(state="disabled")
        update_btn_var.set("Downloading...")
        _append_log(f"[Update] Downloading {info.installer_name or 'Kinthrall_Setup.exe'} (v{info.latest_version})...")

        def _worker() -> None:
            last_pct = {"val": -1}

            def _prog(done: int, total: int) -> None:
                if total > 0:
                    pct = int((done * 100) / total)
                    if pct >= last_pct["val"] + 10 or pct == 100:
                        last_pct["val"] = pct
                        root.after(0, lambda p=pct: update_btn_var.set(f"Downloading {p}%"))

            try:
                exe_path = download_installer(info.installer_url, info.latest_version, on_progress=_prog)
            except Exception as exc:
                def _on_err(err_msg: str = str(exc)) -> None:
                    update_state["busy"] = False
                    update_btn.configure(state="normal")
                    update_btn_var.set(f"Update v{info.latest_version}!")
                    _append_log(f"[Update] Download failed: {err_msg}")
                    if messagebox.askyesno(
                        "Download Failed",
                        f"Could not download the installer automatically:\n{err_msg}\n\nOpen the GitHub Releases page in your browser instead?",
                    ):
                        webbrowser.open(info.html_url)
                root.after(0, _on_err)
                return

            def _launch_installer() -> None:
                _append_log(f"[Update] Download complete: {exe_path}. Stopping bridge and launching installer...")
                if is_running:
                    _stop_bridge()
                    if bridge_thread is not None and bridge_thread.is_alive():
                        bridge_thread.join(timeout=2.5)
                try:
                    creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                    )
                    subprocess.Popen([str(exe_path)], creationflags=creationflags)
                    root.destroy()
                except Exception as exc:
                    update_state["busy"] = False
                    update_btn.configure(state="normal")
                    update_btn_var.set(f"Update v{info.latest_version}!")
                    messagebox.showerror("Launch Failed", f"Could not launch installer:\n{exe_path}\n\n{exc}")

            root.after(0, _launch_installer)

        threading.Thread(target=_worker, daemon=True, name="KinthrallUpdater").start()

    def _prompt_update(info: UpdateInfo) -> None:
        notes_block = f"\n\nWhat's new:\n{info.release_notes}" if info.release_notes else ""
        is_frozen_win = bool(getattr(sys, "frozen", False)) and os.name == "nt"
        if is_frozen_win and info.installer_url:
            msg = (
                f"A new version of Kinthrall is available!\n\n"
                f"Current version: v{APP_VERSION}\n"
                f"Latest version:  v{info.latest_version}"
                f"{notes_block}\n\n"
                f"Download and install now?\n"
                f"(Your .env, API keys, registered Kins, and landmarks in %APPDATA%\\Kinthrall are kept safe.)"
            )
            if messagebox.askyesno("Update Available", msg):
                _download_and_run_update(info)
        else:
            source_hint = (
                "Since you are running from Python source, run 'git pull' or download the new installer from GitHub."
                if not is_frozen_win
                else "No Windows .exe installer asset was attached to this release yet."
            )
            msg = (
                f"A new version of Kinthrall is available!\n\n"
                f"Current version: v{APP_VERSION}\n"
                f"Latest version:  v{info.latest_version}"
                f"{notes_block}\n\n"
                f"{source_hint}\n\nOpen GitHub Releases page now?"
            )
            if messagebox.askyesno("Update Available", msg):
                webbrowser.open(info.html_url)

    def _check_updates(*, silent: bool = False) -> None:
        if update_state["busy"]:
            return
        cached: UpdateInfo | None = update_state.get("available")
        if not silent and cached is not None:
            _prompt_update(cached)
            return

        update_state["busy"] = True
        if not silent:
            update_btn.configure(state="disabled")
            update_btn_var.set("Checking...")

        def _worker() -> None:
            try:
                info = check_for_github_update(APP_VERSION)
            except Exception as exc:
                def _on_fail(err_msg: str = str(exc)) -> None:
                    update_state["busy"] = False
                    update_btn.configure(state="normal")
                    update_btn_var.set("Check Updates")
                    if not silent:
                        _append_log(f"[Update] Check failed: {err_msg}")
                        if messagebox.askyesno(
                            "Update Check Failed",
                            f"Could not reach GitHub Releases:\n{err_msg}\n\nOpen the Releases page in your browser?",
                        ):
                            webbrowser.open(GITHUB_RELEASES_WEB)
                root.after(0, _on_fail)
                return

            def _on_done() -> None:
                update_state["busy"] = False
                update_btn.configure(state="normal")
                if info is not None:
                    update_state["available"] = info
                    update_btn_var.set(f"Update v{info.latest_version}!")
                    _append_log(
                        f"[Update] New Kinthrall v{info.latest_version} available! Click 'Update v{info.latest_version}!' in the top bar."
                    )
                    if not silent:
                        _prompt_update(info)
                else:
                    update_btn_var.set("Check Updates")
                    if not silent:
                        _append_log(f"[Update] You are running the latest version (v{APP_VERSION}).")
                        messagebox.showinfo(
                            "Up to Date",
                            f"Kinthrall v{APP_VERSION} is already the latest release!",
                        )

            root.after(0, _on_done)

        threading.Thread(target=_worker, daemon=True, name="KinthrallUpdateCheck").start()

    update_btn.configure(command=lambda: _check_updates(silent=False))

    # Periodic UI pump for log lines & live Kin/addon counts
    def _ui_tick() -> None:
        for _ in range(80):
            try:
                line = log_queue.get_nowait()
                _append_log(line)
            except queue.Empty:
                break

        eng = engine_ref.get("engine")
        if is_running and eng is not None:
            try:
                kin_cnt = len(eng.registry)
                addons = sorted(eng.active_addons)
                addon_str = ", ".join(addons) if addons else "None yet"
                stats_var.set(f"Registered Kins: {kin_cnt}   |   Active Addons: {addon_str}   |   Data: {data_dir}")
            except Exception:
                pass
        else:
            stats_var.set(f"Data folder: {data_dir}")

        root.after(200, _ui_tick)

    def _on_close() -> None:
        if is_running:
            _stop_bridge()
            if bridge_thread is not None and bridge_thread.is_alive():
                bridge_thread.join(timeout=2.5)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)

    # Initial setup scan & start UI pump
    _scan_conan_installs()
    _append_log(f"Kinthrall v{APP_VERSION} ready. Settings/data folder: {data_dir}")
    root.after(200, _ui_tick)
    root.after(1500, lambda: _check_updates(silent=True))
    if autostart:
        root.after(400, _start_bridge)

    root.mainloop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Kinthrall — Kindroid Bridge for Conan Exiles")
    parser.add_argument("--autostart", action="store_true", help="Start the bridge automatically on launch")
    parser.add_argument("--headless", action="store_true", help="Run without GUI (console/server mode)")
    args = parser.parse_args()

    if args.headless:
        return _run_headless()
    return run_gui(autostart=args.autostart)


if __name__ == "__main__":
    raise SystemExit(main())
