"""Windows Conan Exiles discovery, ModHttp.ini auto-patcher, and .env file helpers."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from paths import get_bundle_dir, get_data_dir

MODHTTP_SECTION = "[ConanKindroidBridge]"


@dataclass(frozen=True, slots=True)
class ConanTarget:
    """A detected Conan Exiles client or dedicated server ModHttp.ini target."""

    label: str
    ini_path: Path
    kind: str  # "Single-Player / Co-op" or "Dedicated Server"


def build_modhttp_origin_line(host: str = "127.0.0.1", port: int = 8765) -> str:
    clean_host = (host or "127.0.0.1").strip() or "127.0.0.1"
    return f'AllowedOrigin="http://{clean_host}:{int(port)}"'


def is_modhttp_configured(ini_path: Path, host: str = "127.0.0.1", port: int = 8765) -> bool:
    """Return True if *ini_path* already allowlists ``http://<host>:<port>`` under ``[ConanKindroidBridge]``."""
    if not ini_path.exists():
        return False
    try:
        text = ini_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False

    target_url = f"http://{host.strip()}:{int(port)}".lower()
    in_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";") or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_section = line.lower() == MODHTTP_SECTION.lower()
            continue
        if in_section and line.lower().startswith("allowedorigin="):
            if target_url in line.lower():
                return True
    return False


def patch_modhttp_ini(ini_path: Path, host: str = "127.0.0.1", port: int = 8765) -> tuple[bool, str]:
    """Safely create or update *ini_path* to allowlist the Kinthrall localhost bridge.

    Preserves all existing mod sections and entries. Returns ``(changed, message)``.
    """
    origin_line = build_modhttp_origin_line(host, port)
    if is_modhttp_configured(ini_path, host, port):
        return False, f"Already configured: {ini_path}"

    ini_path.parent.mkdir(parents=True, exist_ok=True)
    if not ini_path.exists():
        content = f"{MODHTTP_SECTION}\n{origin_line}\n"
        ini_path.write_text(content, encoding="utf-8")
        return True, f"Created {ini_path}"

    lines = ini_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    out_lines: list[str] = []
    found_section = False
    inserted = False

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if found_section and not inserted:
                out_lines.append(origin_line)
                inserted = True
            if stripped.lower() == MODHTTP_SECTION.lower():
                found_section = True
        out_lines.append(line)

    if found_section and not inserted:
        out_lines.append(origin_line)
        inserted = True
    elif not found_section:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        out_lines.append(MODHTTP_SECTION)
        out_lines.append(origin_line)

    ini_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return True, f"Updated {ini_path}"


def resolve_modhttp_path_from_folder(folder: Path) -> ConanTarget | None:
    """Infer the proper ``ModHttp.ini`` path from any user-selected Conan/server folder."""
    p = folder.resolve()
    if p.is_file() and p.name.lower() == "modhttp.ini":
        kind = "Dedicated Server" if "windowsserver" in str(p.parent).lower() else "Single-Player / Co-op"
        return ConanTarget(label=f"{kind} — {p.parent}", ini_path=p, kind=kind)

    # Direct WindowsServer / Windows config folder selected
    low_name = p.name.lower()
    if low_name == "windowsserver":
        return ConanTarget(
            label=f"Dedicated Server — {p}",
            ini_path=p / "ModHttp.ini",
            kind="Dedicated Server",
        )
    if low_name == "windows" and p.parent.name.lower() == "config":
        return ConanTarget(
            label=f"Single-Player / Co-op — {p}",
            ini_path=p / "ModHttp.ini",
            kind="Single-Player / Co-op",
        )

    # Look for ConanSandbox inside selected folder or parent
    candidates = [p, p / "ConanSandbox"]
    if p.name.lower() == "conansandbox":
        candidates = [p]
    for cand in candidates:
        saved_cfg = cand / "Saved" / "Config"
        if (saved_cfg / "WindowsServer").exists() or "server" in str(p).lower():
            return ConanTarget(
                label=f"Dedicated Server — {p}",
                ini_path=saved_cfg / "WindowsServer" / "ModHttp.ini",
                kind="Dedicated Server",
            )
        if saved_cfg.exists() or (cand / "Content").exists() or (cand / "Binaries").exists():
            return ConanTarget(
                label=f"Single-Player / Co-op — {p}",
                ini_path=saved_cfg / "Windows" / "ModHttp.ini",
                kind="Single-Player / Co-op",
            )

    # Fallback: treat folder as a Conan root or Dedicated Server root
    is_srv = "server" in str(p).lower()
    sub = "WindowsServer" if is_srv else "Windows"
    kind = "Dedicated Server" if is_srv else "Single-Player / Co-op"
    return ConanTarget(
        label=f"{kind} — {p}",
        ini_path=p / "ConanSandbox" / "Saved" / "Config" / sub / "ModHttp.ini",
        kind=kind,
    )


def _find_steam_roots() -> list[Path]:
    """Discover Steam root folders and all Steam library roots on Windows."""
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        try:
            rp = path.resolve()
        except OSError:
            return
        key = str(rp).lower()
        if key not in seen and rp.exists():
            seen.add(key)
            roots.append(rp)

    # 1. Windows registry (HKCU / HKLM)
    if os.name == "nt":
        try:
            import winreg

            reg_checks = [
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ]
            for hive, subkey, valname in reg_checks:
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        raw, _ = winreg.QueryValueEx(key, valname)
                        if raw:
                            _add(Path(str(raw)))
                except OSError:
                    continue
        except Exception:
            pass

    # 2. Common Steam locations across drives
    for drive in ("C", "D", "E", "F", "G"):
        _add(Path(f"{drive}:/Program Files (x86)/Steam"))
        _add(Path(f"{drive}:/Steam"))
        _add(Path(f"{drive}:/SteamLibrary"))
        _add(Path(f"{drive}:/Games/Steam"))
        _add(Path(f"{drive}:/Games/SteamLibrary"))

    # 3. Parse libraryfolders.vdf from any discovered Steam root
    for base in list(roots):
        vdf = base / "steamapps" / "libraryfolders.vdf"
        if vdf.exists():
            try:
                text = vdf.read_text(encoding="utf-8", errors="ignore")
                for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                    raw_p = m.group(1).replace("\\\\", "\\")
                    _add(Path(raw_p))
            except OSError:
                pass

    return roots


def discover_conan_targets() -> list[ConanTarget]:
    """Auto-detect Conan Exiles client and Dedicated Server ModHttp.ini locations."""
    targets: list[ConanTarget] = []
    seen_paths: set[str] = set()

    def _add_target(label: str, ini_path: Path, kind: str) -> None:
        key = str(ini_path).lower()
        if key not in seen_paths:
            seen_paths.add(key)
            targets.append(ConanTarget(label=label, ini_path=ini_path, kind=kind))

    # 1. Steam libraries (Conan Exiles + Conan Exiles Dedicated Server)
    for root in _find_steam_roots():
        common = root / "steamapps" / "common"
        if not common.exists():
            continue
        for folder_name, kind, sub in (
            ("Conan Exiles", "Single-Player / Co-op", "Windows"),
            ("Conan Exiles Dedicated Server", "Dedicated Server", "WindowsServer"),
        ):
            game_dir = common / folder_name
            if game_dir.exists():
                ini = game_dir / "ConanSandbox" / "Saved" / "Config" / sub / "ModHttp.ini"
                _add_target(f"{kind} ({game_dir})", ini, kind)

    # 2. Common standalone Dedicated Server Launcher paths
    for drive in ("C", "D", "E", "F", "G"):
        for rel in (
            "ExilesServer",
            "ConanServer",
            "ConanExilesServer",
            "DedicatedServerLauncher/ConanExilesDedicatedServer",
            "Games/ConanServer",
        ):
            srv_dir = Path(f"{drive}:/{rel}")
            if (srv_dir / "ConanSandbox").exists():
                ini = srv_dir / "ConanSandbox" / "Saved" / "Config" / "WindowsServer" / "ModHttp.ini"
                _add_target(f"Dedicated Server ({srv_dir})", ini, "Dedicated Server")

    return targets


# ---------------------------------------------------------------------------
# Safe .env file management (preserves comments & custom user settings)
# ---------------------------------------------------------------------------

def ensure_env_file(env_path: Path | None = None) -> Path:
    """Create ``.env`` in ``get_data_dir()`` from bundled ``.env.example`` if missing."""
    path = env_path or (get_data_dir() / ".env")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        example = get_bundle_dir() / ".env.example"
        if example.exists():
            path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            path.write_text(
                "KINDROID_API_KEY=\n"
                "HTTP_BRIDGE_ENABLED=true\n"
                "HTTP_BRIDGE_HOST=127.0.0.1\n"
                "HTTP_BRIDGE_PORT=8765\n",
                encoding="utf-8",
            )
    return path


def read_env_values(env_path: Path | None = None) -> dict[str, str]:
    """Read active ``KEY=VALUE`` pairs from ``.env`` (ignoring commented lines)."""
    path = ensure_env_file(env_path)
    result: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            result[k] = v
    return result


def write_env_values(updates: dict[str, str], env_path: Path | None = None) -> Path:
    """Update or append ``KEY=VALUE`` entries in ``.env`` while preserving custom lines."""
    path = ensure_env_file(env_path)
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    remaining = dict(updates)
    out_lines: list[str] = []

    key_pattern = re.compile(r"^\s*#?\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")
    for line in lines:
        m = key_pattern.match(line)
        if m:
            key = m.group(1)
            if key in remaining:
                val = remaining.pop(key)
                out_lines.append(f"{key}={val}")
                continue
        out_lines.append(line)

    if remaining:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        for key, val in remaining.items():
            out_lines.append(f"{key}={val}")

    path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return path
