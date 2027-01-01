"""Configuration loading and structured logging setup for conan_kindroid_bridge."""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv

from paths import get_bundled_file, get_data_dir

SERVICE_NAME = "conan_kindroid_bridge"


@dataclass(slots=True)
class BridgeConfig:
    """Runtime settings loaded from environment variables / ``.env``."""

    kindroid_api_key: str
    kindroid_api_url: str = "https://api.kindroid.ai/v1/send-message"
    ipc_dir: Path = Path("./ipc")
    registry_path: Path = Path("./kin_registry.json")
    key_vault_path: Path = Path("./player_api_keys.json")
    locations_path: Path = Path("./locations.json")
    player_landmarks_path: Path = Path("./player_landmarks.json")
    log_dir: Path = Path("./logs")
    log_level: str = "INFO"

    # Timing & simulation parameters
    heartbeat_interval_sec: float = 900.0
    travel_tick_sec: float = 5.0
    travel_speed_units_per_sec: float = 450.0

    # Kin-to-Kin proximity chat & anti-loop guardrails
    kin_chat_radius_units: float = 3000.0
    kin_chat_max_turns: int = 2
    kin_chat_cooldown_sec: float = 300.0
    human_chat_reset_window_sec: float = 120.0
    name_directed_chat: bool = True

    # Kindroid API pacing & IPC watcher fallback interval
    kin_api_cooldown_sec: float = 2.0
    ipc_poll_interval_sec: float = 0.5

    # Optional localhost HTTP bridge (used by UE5 Start Http Request)
    http_bridge_enabled: bool = True
    http_bridge_host: str = "127.0.0.1"
    http_bridge_port: int = 8765

    # Thrall v0.4.0 gameplay features (configurable per server)
    thrall_inventory_slots: int = 20
    allow_thrall_gathering: bool = True
    allow_thrall_crafting: bool = True
    allow_furniture_pose_snap: bool = True
    allow_autonomous_task_callbacks: bool = True
    task_callback_cooldown_sec: float = 15.0
    enable_combat_alerts: bool = True
    combat_alert_cooldown_sec: float = 30.0
    combat_low_hp_threshold: float = 35.0

    # Optional comma-separated addon IDs to pre-enable (e.g. "devious_desires,songweaver")
    enabled_addons: tuple[str, ...] = ()

    # Optional Kinthrall_Songweaver addon settings (OpenRouter / Grok / Groq / OpenAI / Gemini / Ollama)
    songweaver_provider: str = "auto"
    songweaver_api_url: str = ""
    songweaver_api_key: str = ""
    songweaver_model: str = ""
    gemini_api_key: str = ""
    gemini_model: str = ""
    songweaver_player_cooldown_sec: float = 15.0
    songweaver_kin_cooldown_sec: float = 60.0
    songweaver_require_player_lute: bool = False
    songweaver_allow_items: bool = True
    songweaver_allow_keys: bool = True
    songweaver_allow_teleport: bool = True
    songweaver_allow_sorcery: bool = True
    songweaver_extra_spells_path: Path = Path("./songweaver_extra_spells.json")

    @classmethod
    def from_env(
        cls,
        env_file: Path | str | None = None,
        *,
        override_env: bool = False,
    ) -> BridgeConfig:
        """Load configuration from ``.env`` (if present) and process environment."""
        data_dir = get_data_dir()
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=override_env)
        else:
            default_env = data_dir / ".env"
            if default_env.exists():
                load_dotenv(dotenv_path=default_env, override=override_env)
            else:
                load_dotenv(override=override_env)

        def _resolve_path(env_var: str, default_rel: str) -> Path:
            raw = os.getenv(env_var, default_rel).strip()
            p = Path(raw)
            return p if p.is_absolute() else (data_dir / p).resolve()

        raw_locs = os.getenv("LOCATIONS_PATH", "").strip()
        if raw_locs:
            p_loc = Path(raw_locs)
            locations_path = p_loc if p_loc.is_absolute() else (data_dir / p_loc).resolve()
        else:
            locations_path = get_bundled_file("locations.json")

        raw_extra_spells = os.getenv("SONGWEAVER_EXTRA_SPELLS_PATH", "").strip()
        if raw_extra_spells:
            p_esp = Path(raw_extra_spells)
            songweaver_extra_spells_path = (
                p_esp if p_esp.is_absolute() else (data_dir / p_esp).resolve()
            )
        else:
            local_esp = (data_dir / "songweaver_extra_spells.json").resolve()
            songweaver_extra_spells_path = (
                local_esp if local_esp.exists() else get_bundled_file("songweaver_extra_spells.json")
            )

        return cls(
            kindroid_api_key=os.getenv("KINDROID_API_KEY", "").strip(),
            kindroid_api_url=os.getenv(
                "KINDROID_API_URL", "https://api.kindroid.ai/v1/send-message"
            ).strip(),
            ipc_dir=_resolve_path("IPC_DIR", "./ipc"),
            registry_path=_resolve_path("REGISTRY_PATH", "./kin_registry.json"),
            key_vault_path=_resolve_path("KEY_VAULT_PATH", "./player_api_keys.json"),
            locations_path=locations_path,
            player_landmarks_path=_resolve_path(
                "PLAYER_LANDMARKS_PATH", "./player_landmarks.json"
            ),
            log_dir=_resolve_path("LOG_DIR", "./logs"),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            heartbeat_interval_sec=float(os.getenv("HEARTBEAT_INTERVAL_SEC", "900")),
            travel_tick_sec=float(os.getenv("TRAVEL_TICK_SEC", "5.0")),
            travel_speed_units_per_sec=float(
                os.getenv("TRAVEL_SPEED_UNITS_PER_SEC", "450.0")
            ),
            kin_chat_radius_units=float(os.getenv("KIN_CHAT_RADIUS_UNITS", "3000.0")),
            kin_chat_max_turns=int(os.getenv("KIN_CHAT_MAX_TURNS", "2")),
            kin_chat_cooldown_sec=float(os.getenv("KIN_CHAT_COOLDOWN_SEC", "300.0")),
            human_chat_reset_window_sec=float(
                os.getenv("HUMAN_CHAT_RESET_WINDOW_SEC", "120.0")
            ),
            name_directed_chat=os.getenv("NAME_DIRECTED_CHAT", "true").strip().lower()
            in ("1", "true", "yes", "on"),
            kin_api_cooldown_sec=float(os.getenv("KIN_API_COOLDOWN_SEC", "2.0")),
            ipc_poll_interval_sec=float(os.getenv("IPC_POLL_INTERVAL_SEC", "0.5")),
            http_bridge_enabled=os.getenv("HTTP_BRIDGE_ENABLED", "true").strip().lower()
            in ("1", "true", "yes", "on"),
            http_bridge_host=os.getenv("HTTP_BRIDGE_HOST", "127.0.0.1").strip(),
            http_bridge_port=int(os.getenv("HTTP_BRIDGE_PORT", "8765")),
            thrall_inventory_slots=max(0, int(os.getenv("THRALL_INVENTORY_SLOTS", "20"))),
            allow_thrall_gathering=os.getenv("ALLOW_THRALL_GATHERING", "true")
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            allow_thrall_crafting=os.getenv("ALLOW_THRALL_CRAFTING", "true")
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            allow_furniture_pose_snap=os.getenv("ALLOW_FURNITURE_POSE_SNAP", "true")
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            allow_autonomous_task_callbacks=os.getenv(
                "ENABLE_AUTONOMOUS_TASK_CALLBACKS", "true"
            )
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            task_callback_cooldown_sec=float(
                os.getenv("TASK_CALLBACK_COOLDOWN_SEC", "15.0")
            ),
            enable_combat_alerts=os.getenv("ENABLE_COMBAT_ALERTS", "true")
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            combat_alert_cooldown_sec=float(
                os.getenv("COMBAT_ALERT_COOLDOWN_SEC", "30.0")
            ),
            combat_low_hp_threshold=float(
                os.getenv("COMBAT_LOW_HP_THRESHOLD", "35.0")
            ),
            enabled_addons=tuple(
                a.strip().lower()
                for a in os.getenv("ENABLED_ADDONS", "").split(",")
                if a.strip()
            ),
            songweaver_provider=os.getenv("SONGWEAVER_PROVIDER", "auto").strip().lower()
            or "auto",
            songweaver_api_url=os.getenv("SONGWEAVER_API_URL", "").strip(),
            songweaver_api_key=os.getenv("SONGWEAVER_API_KEY", "").strip(),
            songweaver_model=os.getenv("SONGWEAVER_MODEL", "").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=os.getenv("GEMINI_MODEL", "").strip(),
            songweaver_player_cooldown_sec=float(
                os.getenv("SONGWEAVER_PLAYER_COOLDOWN_SEC", "15.0")
            ),
            songweaver_kin_cooldown_sec=float(
                os.getenv("SONGWEAVER_KIN_COOLDOWN_SEC", "60.0")
            ),
            songweaver_require_player_lute=os.getenv(
                "SONGWEAVER_REQUIRE_PLAYER_LUTE", "false"
            )
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            songweaver_allow_items=os.getenv("SONGWEAVER_ALLOW_ITEMS", "true")
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            songweaver_allow_keys=os.getenv("SONGWEAVER_ALLOW_KEYS", "true")
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            songweaver_allow_teleport=os.getenv("SONGWEAVER_ALLOW_TELEPORT", "true")
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            songweaver_allow_sorcery=os.getenv("SONGWEAVER_ALLOW_SORCERY", "true")
            .strip()
            .lower()
            in ("1", "true", "yes", "on"),
            songweaver_extra_spells_path=songweaver_extra_spells_path,
        )


def configure_logging(
    log_dir: Path,
    log_level: str = "INFO",
    *,
    extra_handlers: list[logging.Handler] | None = None,
) -> logging.Logger:
    """Configure root logging with a rotating file handler and optional console output."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"{SERVICE_NAME}.log"

    level = getattr(logging, log_level.upper(), logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Clear existing handlers to avoid duplicate output if re-configured
    for existing in list(root_logger.handlers):
        root_logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass

    if sys.stdout is not None:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(level)
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)

    file_handler = RotatingFileHandler(
        filename=log_file,
        maxBytes=5 * 1024 * 1024,  # 5 MB per file
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    for handler in extra_handlers or ():
        if handler.formatter is None:
            handler.setFormatter(formatter)
        handler.setLevel(level)
        root_logger.addHandler(handler)

    # Reduce third-party library noise
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("watchdog").setLevel(logging.WARNING)

    return logging.getLogger(SERVICE_NAME)
