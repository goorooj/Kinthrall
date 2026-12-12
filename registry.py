"""Persistent Kin registry (kin_registry.json) and Exiled Lands location directory."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from models import Position, ThrallRecord

logger = logging.getLogger("conan_kindroid_bridge.registry")


def atomic_write_json(path: Path, payload: Any, *, retries: int = 5) -> None:
    """Write JSON atomically via temp-file rename with Windows retry tolerance."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    encoded = json.dumps(payload, indent=2, ensure_ascii=False)

    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            with tmp_path.open("w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            return
        except (PermissionError, OSError) as exc:
            last_exc = exc
            time.sleep(0.025 * (attempt + 1))

    # Clean up orphaned temp file on failure
    try:
        if tmp_path.exists():
            tmp_path.unlink()
    except OSError:
        pass
    raise OSError(f"Failed atomic JSON write to {path}: {last_exc}") from last_exc


def _normalize_key(name: str) -> str:
    """Normalize a location name for case/punctuation-insensitive matching."""
    return re.sub(r"[^a-z0-9]+", "", name.lower())


class LocationDirectory:
    """Named Conan Exiles Exiled Lands locations mapped to UE (X, Y, Z) coordinates."""

    def __init__(self, locations_path: Path) -> None:
        self.locations_path = locations_path
        self._locations: dict[str, Position] = {}
        self._normalized_index: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        if not self.locations_path.exists():
            logger.warning("Locations file not found at %s", self.locations_path)
            self._locations = {}
            self._normalized_index = {}
            return

        with self.locations_path.open("r", encoding="utf-8") as fh:
            raw: dict[str, dict[str, float]] = json.load(fh)

        self._locations = {
            name: Position.model_validate(coords) for name, coords in raw.items()
        }
        self._normalized_index = {
            _normalize_key(name): name for name in self._locations
        }
        logger.info(
            "Loaded %d Exiled Lands locations from %s",
            len(self._locations),
            self.locations_path,
        )

    @property
    def names(self) -> list[str]:
        return list(self._locations.keys())

    def resolve(self, query: str) -> tuple[str, Position] | None:
        """Resolve a location name (exact, case-insensitive, or substring match)."""
        if not query:
            return None

        if query in self._locations:
            return query, self._locations[query].model_copy()

        norm = _normalize_key(query)
        canonical = self._normalized_index.get(norm)
        if canonical is not None:
            return canonical, self._locations[canonical].model_copy()

        # Partial substring match (e.g., "Unnamed City" -> "The Unnamed City")
        for norm_key, loc_name in self._normalized_index.items():
            if norm and (norm in norm_key or norm_key in norm):
                return loc_name, self._locations[loc_name].model_copy()

        return None

    def nearest_location(self, pos: Position) -> tuple[str, float]:
        """Return ``(nearest_landmark_name, distance_in_ue_units)`` for *pos*."""
        if not self._locations:
            return ("Exiled Lands Wilderness", 0.0)

        best_name = "Exiled Lands Wilderness"
        best_dist = float("inf")
        for name, loc_pos in self._locations.items():
            dist = pos.distance_to(loc_pos)
            if dist < best_dist:
                best_dist = dist
                best_name = name
        return best_name, best_dist

    def describe_position(self, pos: Position) -> str:
        """Human-readable location description for AI context prompts."""
        name, dist = self.nearest_location(pos)
        meters = dist / 100.0
        if dist <= 15000.0:
            return f"at {name}"
        return f"near {name} (~{meters:.0f}m away)"


class KinRegistry:
    """Persistent JSON database of registered Kindroid thralls."""

    def __init__(self, registry_path: Path) -> None:
        self.registry_path = registry_path
        self._records: dict[str, ThrallRecord] = {}
        self.load()

    def load(self) -> None:
        if not self.registry_path.exists():
            logger.info(
                "Registry file %s not found; starting with empty registry.",
                self.registry_path,
            )
            self._records = {}
            self.save()
            return

        try:
            raw_text = self.registry_path.read_text(encoding="utf-8").strip()
            if not raw_text:
                self._records = {}
                return
            raw_data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            logger.error(
                "Failed to load kin_registry.json (%s); starting empty.", exc
            )
            self._records = {}
            return

        if not isinstance(raw_data, dict):
            logger.error("Unexpected kin_registry.json format (expected JSON object).")
            self._records = {}
            return

        loaded: dict[str, ThrallRecord] = {}
        for thrall_id, item in raw_data.items():
            try:
                record = ThrallRecord.model_validate(item)
                loaded[record.thrall_id] = record
            except Exception as exc:
                logger.warning("Skipping invalid registry entry %s: %s", thrall_id, exc)

        # Deduplicate any stale/ghost records sharing the same globally-unique kin_id
        # (keeping the most recently active entry).
        by_kin: dict[str, ThrallRecord] = {}
        pruned: list[ThrallRecord] = []
        for record in loaded.values():
            key = record.kin_id.strip()
            if not key:
                continue
            prev = by_kin.get(key)
            if prev is None:
                by_kin[key] = record
            elif record.last_active_ts >= prev.last_active_ts:
                pruned.append(prev)
                by_kin[key] = record
            else:
                pruned.append(record)

        for ghost in pruned:
            loaded.pop(ghost.thrall_id, None)
            logger.warning(
                "Pruned stale duplicate Kin %s (%r, owner=%r, kin_id=%s) on startup",
                ghost.thrall_id,
                ghost.thrall_name,
                ghost.owner_steam_id,
                ghost.kin_id,
            )

        self._records = loaded
        if pruned:
            self.save()
        logger.info(
            "Loaded %d registered Kin(s) from %s",
            len(self._records),
            self.registry_path,
        )

    def save(self) -> None:
        serialized = {
            thrall_id: record.model_dump(mode="json")
            for thrall_id, record in self._records.items()
        }
        atomic_write_json(self.registry_path, serialized)

    def get(self, thrall_id: str) -> ThrallRecord | None:
        return self._records.get(thrall_id)

    def all(self) -> list[ThrallRecord]:
        return list(self._records.values())

    def upsert(self, record: ThrallRecord, *, persist: bool = True) -> ThrallRecord:
        self._records[record.thrall_id] = record
        if persist:
            self.save()
        return record

    def remove(self, thrall_id: str, *, persist: bool = True) -> ThrallRecord | None:
        removed = self._records.pop(thrall_id, None)
        if removed is not None and persist:
            self.save()
        return removed

    def find_by_owner(self, owner_steam_id: str) -> list[ThrallRecord]:
        """Return all registered Kins belonging to *owner_steam_id*."""
        target = owner_steam_id.strip()
        if not target:
            return []
        return [
            rec for rec in self._records.values() if rec.owner_steam_id.strip() == target
        ]

    def find_duplicates_for_kin(
        self,
        kin_id: str,
        owner_steam_id: str = "",
        *,
        exclude_thrall_id: str | None = None,
    ) -> list[ThrallRecord]:
        """Return any existing records sharing *kin_id* (globally unique per Kindroid).

        Matches regardless of *owner_steam_id* so Funcom ``#NNNNN`` suffix changes
        or server/singleplayer transfers never leave a stale ghost Kin behind.
        """
        _ = owner_steam_id
        target_kin = kin_id.strip()
        if not target_kin:
            return []
        matches: list[ThrallRecord] = []
        for rec in self._records.values():
            if exclude_thrall_id and rec.thrall_id == exclude_thrall_id:
                continue
            if rec.kin_id.strip() != target_kin:
                continue
            matches.append(rec)
        matches.sort(key=lambda r: r.last_active_ts, reverse=True)
        return matches

    def find_nearby(
        self,
        origin: Position,
        radius_units: float,
        *,
        exclude_thrall_id: str | None = None,
        exclude_kin_id: str | None = None,
        only_online: bool = True,
    ) -> list[tuple[ThrallRecord, float]]:
        """Return ``(thrall, distance)`` for all registered Kins within *radius_units*."""
        matches: list[tuple[ThrallRecord, float]] = []
        for record in self._records.values():
            if exclude_thrall_id and record.thrall_id == exclude_thrall_id:
                continue
            if exclude_kin_id and record.kin_id == exclude_kin_id:
                continue
            if only_online and not record.is_online:
                continue
            dist = origin.distance_to(record.current_pos)
            if dist <= radius_units:
                matches.append((record, dist))
        matches.sort(key=lambda pair: pair[1])
        return matches

    def __len__(self) -> int:
        return len(self._records)
