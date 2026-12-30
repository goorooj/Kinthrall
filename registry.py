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
    return re.sub(r"[^a-z0-9äöüß]+", "", name.lower())


def _normalize_owner_id(owner_id: str | None) -> str:
    """Normalize an owner Steam/account identifier for per-player landmark storage."""
    cleaned = (owner_id or "").strip()
    return cleaned if cleaned else "default"


def _sanitize_landmark_name(raw: str) -> str:
    """Clean a user- or Kin-provided landmark name (max 40 chars, no commas/brackets)."""
    cleaned = raw.strip().strip("\"'`[]()")
    cleaned = re.sub(r"[,;\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 40:
        cleaned = cleaned[:40].rstrip()
    return cleaned


_RESERVED_LANDMARK_KEYS = frozenset(
    {"wander", "stop", "none", "clear", "cancel", "here", "list", "delete", "remove"}
)


class LocationDirectory:
    """Named Exiled Lands locations + per-player saved personal landmarks."""

    MAX_LANDMARKS_PER_OWNER = 25

    def __init__(
        self,
        locations_path: Path,
        *,
        player_landmarks_path: Path | None = None,
    ) -> None:
        self.locations_path = locations_path
        self.player_landmarks_path = player_landmarks_path
        self._locations: dict[str, Position] = {}
        self._normalized_index: dict[str, str] = {}
        self._personal: dict[str, dict[str, Position]] = {}
        self.load()

    def load(self) -> None:
        if not self.locations_path.exists():
            logger.warning("Locations file not found at %s", self.locations_path)
            self._locations = {}
            self._normalized_index = {}
        else:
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

        self._load_personal()

    def _load_personal(self) -> None:
        self._personal = {}
        if self.player_landmarks_path is None or not self.player_landmarks_path.exists():
            return
        try:
            raw_text = self.player_landmarks_path.read_text(encoding="utf-8").strip()
            if not raw_text:
                return
            raw_data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "Failed to load personal landmarks from %s (%s); starting empty.",
                self.player_landmarks_path,
                exc,
            )
            return

        if not isinstance(raw_data, dict):
            return

        total = 0
        for owner_key, places in raw_data.items():
            if not isinstance(places, dict):
                continue
            bucket: dict[str, Position] = {}
            for pname, coords in places.items():
                try:
                    clean_name = _sanitize_landmark_name(str(pname))
                    if clean_name:
                        bucket[clean_name] = Position.model_validate(coords)
                        total += 1
                except Exception:
                    continue
            if bucket:
                self._personal[_normalize_owner_id(str(owner_key))] = bucket
        if total:
            logger.info(
                "Loaded %d personal player landmark(s) across %d owner(s) from %s",
                total,
                len(self._personal),
                self.player_landmarks_path,
            )

    def _save_personal(self) -> None:
        if self.player_landmarks_path is None:
            return
        payload = {
            owner_key: {name: pos.model_dump() for name, pos in places.items()}
            for owner_key, places in self._personal.items()
            if places
        }
        atomic_write_json(self.player_landmarks_path, payload)

    @property
    def names(self) -> list[str]:
        return list(self._locations.keys())

    def personal_landmarks(self, owner_id: str | None = None) -> dict[str, Position]:
        """Return a copy of the saved personal landmarks for *owner_id*."""
        bucket = self._personal.get(_normalize_owner_id(owner_id), {})
        return {name: pos.model_copy() for name, pos in bucket.items()}

    def names_for(self, owner_id: str | None = None) -> list[str]:
        """Return landmark names with *owner_id*'s personal landmarks prioritized first."""
        personal_bucket = self._personal.get(_normalize_owner_id(owner_id), {})
        result: list[str] = list(personal_bucket.keys())
        seen_norms = {_normalize_key(name) for name in result}
        for name in self._locations:
            if _normalize_key(name) not in seen_norms:
                result.append(name)
        return result

    def set_personal(
        self,
        owner_id: str | None,
        name: str,
        pos: Position,
    ) -> tuple[bool, str]:
        """Save or update a personal landmark for *owner_id* at *pos*.

        Returns ``(True, canonical_name)`` on success or ``(False, error_message)``.
        Newly saved/updated landmarks are moved to the front so they appear first
        in the Kin's ``Landmarks:`` prompt.
        """
        clean_name = _sanitize_landmark_name(name)
        norm = _normalize_key(clean_name)
        if not clean_name or not norm or norm in _RESERVED_LANDMARK_KEYS:
            return False, "Please provide a valid landmark name (e.g. Iron Mine or Home)."

        owner_key = _normalize_owner_id(owner_id)
        bucket = self._personal.setdefault(owner_key, {})

        # Overwrite existing entry with same normalized key (case-insensitive)
        existing_key = next(
            (k for k in bucket if _normalize_key(k) == norm),
            None,
        )
        if existing_key is None and len(bucket) >= self.MAX_LANDMARKS_PER_OWNER:
            return (
                False,
                f"Landmark limit reached ({self.MAX_LANDMARKS_PER_OWNER}). "
                "Remove one with !dellandmark <Name> first.",
            )

        reordered: dict[str, Position] = {clean_name: pos.model_copy()}
        for k, v in bucket.items():
            if k != existing_key:
                reordered[k] = v
        self._personal[owner_key] = reordered
        self._save_personal()
        return True, clean_name

    def remove_personal(self, owner_id: str | None, query: str) -> str | None:
        """Delete a matching personal landmark for *owner_id* and return its removed name."""
        clean_query = _sanitize_landmark_name(query)
        norm = _normalize_key(clean_query)
        if not norm:
            return None

        owner_key = _normalize_owner_id(owner_id)
        bucket = self._personal.get(owner_key)
        if not bucket:
            return None

        target_key: str | None = None
        if clean_query in bucket:
            target_key = clean_query
        else:
            for k in bucket:
                if _normalize_key(k) == norm:
                    target_key = k
                    break
        if target_key is None:
            for k in bucket:
                kn = _normalize_key(k)
                if norm in kn or kn in norm:
                    target_key = k
                    break

        if target_key is None:
            return None

        bucket.pop(target_key, None)
        if not bucket:
            self._personal.pop(owner_key, None)
        self._save_personal()
        return target_key

    def resolve(
        self,
        query: str,
        *,
        owner_id: str | None = None,
    ) -> tuple[str, Position] | None:
        """Resolve a location name: checks *owner_id*'s personal landmarks first, then global."""
        if not query:
            return None

        norm = _normalize_key(query)

        # 1. Check owner's personal landmarks first (exact -> normalized -> substring)
        if owner_id is not None or "default" in self._personal:
            bucket = self._personal.get(_normalize_owner_id(owner_id), {})
            if query in bucket:
                return query, bucket[query].model_copy()
            for pname, ppos in bucket.items():
                if norm and _normalize_key(pname) == norm:
                    return pname, ppos.model_copy()
            for pname, ppos in bucket.items():
                pnorm = _normalize_key(pname)
                if norm and pnorm and (norm in pnorm or pnorm in norm):
                    return pname, ppos.model_copy()

        # 2. Fall back to global Exiled Lands landmarks
        if query in self._locations:
            return query, self._locations[query].model_copy()

        canonical = self._normalized_index.get(norm)
        if canonical is not None:
            return canonical, self._locations[canonical].model_copy()

        # Partial substring match (e.g., "Unnamed City" -> "The Unnamed City")
        for norm_key, loc_name in self._normalized_index.items():
            if norm and (norm in norm_key or norm_key in norm):
                return loc_name, self._locations[loc_name].model_copy()

        return None

    def nearest_location(
        self,
        pos: Position,
        *,
        owner_id: str | None = None,
    ) -> tuple[str, float]:
        """Return ``(nearest_landmark_name, distance_in_ue_units)`` for *pos*."""
        personal_bucket = self._personal.get(_normalize_owner_id(owner_id), {})
        if not self._locations and not personal_bucket:
            return ("Exiled Lands Wilderness", 0.0)

        best_name = "Exiled Lands Wilderness"
        best_dist = float("inf")
        for name, loc_pos in personal_bucket.items():
            dist = pos.distance_to(loc_pos)
            if dist < best_dist:
                best_dist = dist
                best_name = name
        for name, loc_pos in self._locations.items():
            dist = pos.distance_to(loc_pos)
            if dist < best_dist:
                best_dist = dist
                best_name = name
        return best_name, best_dist

    def nearest_personal_landmark(
        self,
        pos: Position,
        *,
        owner_id: str | None = None,
        max_dist_units: float = 1000.0,
    ) -> str:
        """Return the closest personal landmark name within *max_dist_units*, else ``""``."""
        personal_bucket = self._personal.get(_normalize_owner_id(owner_id), {})
        if not personal_bucket:
            return ""
        best_name = ""
        best_dist = max_dist_units
        for name, loc_pos in personal_bucket.items():
            dist = pos.distance_to(loc_pos)
            if dist <= best_dist:
                best_dist = dist
                best_name = name
        return best_name

    def describe_position(
        self,
        pos: Position,
        *,
        owner_id: str | None = None,
    ) -> str:
        """Human-readable location description for AI context prompts."""
        personal_bucket = self._personal.get(_normalize_owner_id(owner_id), {})
        name, dist = self.nearest_location(pos, owner_id=owner_id)
        meters = dist / 100.0
        at_threshold = 2500.0 if name in personal_bucket else 15000.0
        if dist <= at_threshold:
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
