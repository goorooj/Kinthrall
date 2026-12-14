"""Server-only per-player Kindroid API key vault.

Stores player-provided Kindroid API keys strictly server-side in a dedicated
JSON file (gitignored, never written into ``kin_registry.json`` or UE5
SaveGames/replicated properties, and never logged in plaintext).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger("conan_kindroid_bridge.key_vault")


def mask_api_key(key: str) -> str:
    """Return a safe, redacted representation of a Kindroid API key for logs."""
    cleaned = key.strip()
    if len(cleaned) <= 7:
        return "***"
    return f"{cleaned[:5]}...{cleaned[-3:]}"


class KeyVault:
    """Manages per-player (and per-thrall fallback) Kindroid API keys on disk."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._by_owner: dict[str, str] = {}
        self._by_thrall: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            logger.info(
                "Per-player key vault %s not found; starting empty (using default .env key).",
                self.path,
            )
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load key vault %s (%s); starting empty.", self.path, exc)
            return

        if isinstance(raw, dict):
            owners = raw.get("owners")
            thralls = raw.get("thralls")
            if isinstance(owners, dict):
                self._by_owner = {
                    str(k).strip(): str(v).strip()
                    for k, v in owners.items()
                    if str(k).strip() and str(v).strip()
                }
            if isinstance(thralls, dict):
                self._by_thrall = {
                    str(k).strip(): str(v).strip()
                    for k, v in thralls.items()
                    if str(k).strip() and str(v).strip()
                }
            # Also support flat {owner_id: api_key} format if admin edited manually
            if owners is None and thralls is None:
                self._by_owner = {
                    str(k).strip(): str(v).strip()
                    for k, v in raw.items()
                    if str(k).strip() and isinstance(v, str) and v.strip()
                }
        logger.info(
            "Loaded per-player Kindroid key vault (%d owner key(s), %d thrall key(s)) from %s",
            len(self._by_owner),
            len(self._by_thrall),
            self.path,
        )

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "owners": dict(sorted(self._by_owner.items())),
            "thralls": dict(sorted(self._by_thrall.items())),
        }
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, self.path)

    def set_key(
        self,
        *,
        api_key: str,
        owner_id: str = "",
        thrall_id: str = "",
        persist: bool = True,
    ) -> bool:
        """Store a player's API key under their owner_id (or thrall_id fallback)."""
        cleaned = api_key.strip()
        if not cleaned or cleaned == "kn_your_key_here":
            return False

        owner = owner_id.strip()
        thrall = thrall_id.strip()
        if owner:
            self._by_owner[owner] = cleaned
            # Remove redundant thrall-specific override if owner key is now set
            if thrall and thrall in self._by_thrall:
                self._by_thrall.pop(thrall, None)
            logger.info(
                "Stored per-player Kindroid API key (%s) for owner=%r",
                mask_api_key(cleaned),
                owner,
            )
        elif thrall:
            self._by_thrall[thrall] = cleaned
            logger.info(
                "Stored per-thrall Kindroid API key (%s) for thrall_id=%r",
                mask_api_key(cleaned),
                thrall,
            )
        else:
            return False

        if persist:
            self.save()
        return True

    def remove_key(
        self,
        *,
        owner_id: str = "",
        thrall_id: str = "",
        persist: bool = True,
    ) -> bool:
        """Delete a stored API key when a player opts back into client-local mode."""
        removed = False
        owner = owner_id.strip()
        thrall = thrall_id.strip()
        if owner and owner in self._by_owner:
            self._by_owner.pop(owner, None)
            removed = True
            logger.info("Removed server-stored Kindroid API key for owner=%r", owner)
        if thrall and thrall in self._by_thrall:
            self._by_thrall.pop(thrall, None)
            removed = True
            logger.info("Removed server-stored Kindroid API key for thrall_id=%r", thrall)
        if removed and persist:
            self.save()
        return removed

    def resolve_key(
        self,
        *,
        owner_id: str = "",
        thrall_id: str = "",
        default: str = "",
    ) -> str:
        """Resolve the API key for a thrall: owner key -> thrall key -> default server key."""
        owner = owner_id.strip()
        if owner and owner in self._by_owner:
            return self._by_owner[owner]
        thrall = thrall_id.strip()
        if thrall and thrall in self._by_thrall:
            return self._by_thrall[thrall]
        return default

    def migrate_thrall_key(
        self,
        old_thrall_id: str,
        new_thrall_id: str,
        *,
        persist: bool = True,
    ) -> bool:
        """Move a thrall-scoped API key after a server restart changes the actor ID."""
        old_id = old_thrall_id.strip()
        new_id = new_thrall_id.strip()
        if not old_id or not new_id or old_id == new_id:
            return False
        if old_id not in self._by_thrall:
            return False
        key = self._by_thrall.pop(old_id)
        if new_id not in self._by_thrall:
            self._by_thrall[new_id] = key
        if persist:
            self.save()
        logger.info("Migrated thrall-scoped API key %r -> %r", old_id, new_id)
        return True
