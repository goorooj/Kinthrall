"""24/7 World Engine: event handling, virtual travel simulator, Kin-to-Kin router, and idle heartbeat."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from config import BridgeConfig
from crafting_catalog import (
    ConanCraftingCatalog,
    build_station_query_spec,
    detect_gather_tool,
    infer_furniture_query_for_pose,
    normalize_resource_category,
)
from dd_poses import STOP_KEYWORDS, DeviousDesiresCatalog
from ipc_bridge import IPCBridge
from key_vault import KeyVault
from kindroid_client import KindroidAPIError, KindroidClient
from models import (
    ActionCommand,
    InboxEvent,
    KeyHostingMode,
    OutboxCommand,
    Position,
    ThrallMode,
    ThrallRecord,
)
from parser import (
    FLOOR_HEIGHT_DIFF_UNITS,
    build_system_prompt,
    describe_relative_position,
    parse_action_response,
    resolve_relative_move,
)
from registry import KinRegistry, LocationDirectory
from songweaver import (
    SongweaverEngine,
    SpellOutcome,
    extract_player_sing_query,
    get_caster_style,
)

logger = logging.getLogger("conan_kindroid_bridge.world_engine")


@dataclass(slots=True)
class PromptJob:
    """Queued asynchronous prompt bound for a specific registered Kin."""

    thrall_id: str
    prompt: str
    source: str = "event"
    enqueued_mono: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class PendingPartnerPose:
    """Deferred 2-actor partner pose waiting for the initiating Kin to walk closer."""

    partner_thrall_id: str
    partner_name: str
    thrall_montage: str
    partner_montage: str
    label: str
    created_ts: float
    retries: int = 0


def current_time_of_day(now: datetime | None = None) -> str:
    """Return a human-readable Exiled Lands time-of-day label."""
    dt = now or datetime.now()
    hour = dt.hour
    if 5 <= hour < 8:
        return "Dawn"
    if 8 <= hour < 12:
        return "Morning"
    if 12 <= hour < 15:
        return "Midday"
    if 15 <= hour < 18:
        return "Afternoon"
    if 18 <= hour < 21:
        return "Dusk"
    if 21 <= hour < 24:
        return "Night"
    return "Late Night"


class WorldEngine:
    """Always-on 24/7 AI brain coordinating all registered Kindroid thralls."""

    def __init__(
        self,
        config: BridgeConfig,
        registry: KinRegistry,
        locations: LocationDirectory,
        kindroid: KindroidClient,
        ipc_bridge: IPCBridge,
        *,
        key_vault: KeyVault | None = None,
        songweaver: SongweaverEngine | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.registry = registry
        self.locations = locations
        self.kindroid = kindroid
        self.ipc_bridge = ipc_bridge
        self.key_vault = key_vault
        self._clock = clock

        self._prompt_queue: asyncio.Queue[str] = asyncio.Queue()
        self._pending_by_thrall: dict[str, list[PromptJob]] = {}
        self._scheduled_thralls: set[str] = set()
        self._thrall_locks: dict[str, asyncio.Lock] = {}
        self._in_flight_tasks: set[asyncio.Task[Any]] = set()
        self._online_owners: set[str] = set()
        self._addons_path = config.registry_path.parent / "active_addons.json"
        self.active_addons: set[str] = set(config.enabled_addons)
        self._load_persisted_addons()
        self.dd_catalog: DeviousDesiresCatalog = DeviousDesiresCatalog()
        self.crafting_catalog: ConanCraftingCatalog = ConanCraftingCatalog()
        self.songweaver: SongweaverEngine = songweaver or SongweaverEngine(
            provider=config.songweaver_provider,
            api_url=config.songweaver_api_url,
            api_key=config.songweaver_api_key or config.gemini_api_key,
            model=config.songweaver_model or config.gemini_model,
            player_cooldown_sec=config.songweaver_player_cooldown_sec,
            kin_cooldown_sec=config.songweaver_kin_cooldown_sec,
            allow_items=config.songweaver_allow_items,
            allow_keys=config.songweaver_allow_keys,
            allow_teleport=config.songweaver_allow_teleport,
            allow_sorcery=config.songweaver_allow_sorcery,
            extra_spells_path=config.songweaver_extra_spells_path,
        )
        self._recent_player_sings: dict[tuple[str, str], float] = {}
        self._recent_landmark_cmds: dict[tuple[str, str], float] = {}
        self._pending_gather_after_move: dict[str, tuple[str, str]] = {}
        self._pending_partner_pose_after_move: dict[str, PendingPartnerPose] = {}
        self._partner_pose_max_direct_dist: float = 380.0
        self._partner_pose_arrive_dist: float = 450.0
        self._pending_partner_pose_timeout_sec: float = 90.0
        self._external_pose_debounce_sec: float = 2.0
        self._pending_external_pose_tasks: dict[str, asyncio.Task[Any]] = {}
        self._active_external_partner_scene: dict[str, tuple[str, str]] = {}
        self._player_positions: dict[str, tuple[str, Position, float]] = {}
        self._player_pos_ttl_sec: float = 300.0
        self._last_task_callback_ts: dict[str, float] = {}
        self._last_combat_alert_ts: dict[str, float] = {}
        self._last_combat_alert_sig: dict[str, str] = {}
        self._low_hp_alerted_until: dict[str, float] = {}
        # Serialize CLIENT_LOCAL Kindroid requests per owner so UE5's single-slot
        # AC_KindroidPlayer.PendingLocalThrallID can never be overwritten mid-flight
        # and swap replies between two local-only Kins (e.g. Krogan & Ylva).
        self._client_local_in_flight: dict[str, tuple[str, float]] = {}
        self._client_local_queue: dict[str, list[tuple[OutboxCommand, str]]] = {}
        self._client_local_timeout_sec: float = 90.0
        self._client_local_max_queue: int = 8
        self._stop_event = asyncio.Event()

    def _load_persisted_addons(self) -> None:
        """Reload previously registered addons so bridge restarts keep them active."""
        if not self._addons_path.exists():
            return
        try:
            raw = json.loads(self._addons_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    aid = str(item).strip().lower()
                    if aid:
                        self.active_addons.add(aid)
            if self.active_addons:
                logger.info(
                    "Restored persisted active addons from %s: %s",
                    self._addons_path,
                    sorted(self.active_addons),
                )
        except Exception as exc:
            logger.warning("Failed to load persisted addons from %s: %s", self._addons_path, exc)

    def _save_persisted_addons(self) -> None:
        """Atomically persist active_addons so restarting Python doesn't drop them."""
        try:
            self._addons_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._addons_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(sorted(self.active_addons), indent=2), encoding="utf-8")
            tmp.replace(self._addons_path)
        except Exception as exc:
            logger.warning("Failed to persist active addons to %s: %s", self._addons_path, exc)

    @property
    def dd_addon_active(self) -> bool:
        """Whether the optional Kinthrall_DeviousDesires addon mod has registered."""
        return "devious_desires" in self.active_addons

    @property
    def songweaver_addon_active(self) -> bool:
        """Whether the optional Kinthrall_Songweaver addon mod has registered."""
        return "songweaver" in self.active_addons

    def request_stop(self) -> None:
        """Signal all background loops to terminate cleanly."""
        self._stop_event.set()
        for task in list(self._pending_external_pose_tasks.values()):
            task.cancel()
        self._pending_external_pose_tasks.clear()

    # ------------------------------------------------------------------
    # Prompt queuing & execution
    # ------------------------------------------------------------------

    def pending_prompt_count(self) -> int:
        """Total number of queued (not yet dispatched) prompts across all Kins."""
        return sum(len(v) for v in self._pending_by_thrall.values())

    def get_latency_summary(self) -> dict[str, dict[str, Any]]:
        """Return rolling Kindroid reply-time stats keyed by thrall name."""
        kin_names = {rec.kin_id: rec.thrall_name for rec in self.registry.all()}
        return self.kindroid.get_latency_summary(kin_names)

    def enqueue_prompt(
        self,
        thrall_id: str,
        prompt: str,
        *,
        source: str = "event",
    ) -> None:
        """Enqueue a prompt for per-Kin coalesced background Kindroid dispatch."""
        bucket = self._pending_by_thrall.setdefault(thrall_id, [])
        bucket.append(PromptJob(thrall_id=thrall_id, prompt=prompt, source=source))
        if thrall_id not in self._scheduled_thralls:
            self._scheduled_thralls.add(thrall_id)
            self._prompt_queue.put_nowait(thrall_id)

    def _pop_coalesced_job(self, thrall_id: str) -> tuple[PromptJob, int] | None:
        """Merge all pending prompts for *thrall_id* into one chronological turn."""
        jobs = self._pending_by_thrall.pop(thrall_id, [])
        if not jobs:
            return None
        if len(jobs) == 1:
            return jobs[0], 1

        # Drop redundant idle heartbeats whenever a real event arrived in the same window
        non_hb = [j for j in jobs if j.source != "heartbeat"]
        effective = non_hb if non_hb else [jobs[-1]]

        # Preserve exact chronological arrival order while skipping identical consecutive lines
        merged_lines: list[str] = []
        sources: list[str] = []
        for j in effective:
            text = j.prompt.strip()
            if text and (not merged_lines or merged_lines[-1] != text):
                merged_lines.append(text)
            if j.source not in sources:
                sources.append(j.source)

        merged_job = PromptJob(
            thrall_id=thrall_id,
            prompt="\n".join(merged_lines),
            source="+".join(sources),
            enqueued_mono=effective[0].enqueued_mono,
        )
        return merged_job, len(jobs)

    async def process_prompt_job(
        self, job: PromptJob, *, merged_count: int = 1
    ) -> ActionCommand | None:
        """Build fresh system context, call Kindroid (or delegate to client), parse tags & route output."""
        thrall = self.registry.get(job.thrall_id)
        if thrall is None:
            logger.debug("Ignoring prompt for unregistered thrall_id=%s", job.thrall_id)
            return None

        if not thrall.is_online:
            logger.debug(
                "Skipping %s prompt for offline CLIENT_LOCAL Kin %s (%s)",
                job.source,
                thrall.thrall_name,
                thrall.thrall_id,
            )
            return None

        nearby_pairs = self.registry.find_nearby(
            thrall.current_pos,
            self.config.kin_chat_radius_units,
            exclude_thrall_id=thrall.thrall_id,
            exclude_kin_id=thrall.kin_id,
            only_online=True,
        )
        nearby_descriptions = self._format_nearby_companions_list(
            thrall, [peer for peer, _ in nearby_pairs[:6]]
        )
        loc_desc = self.locations.describe_position(
            thrall.current_pos, owner_id=thrall.owner_steam_id
        )
        player_rel_info = ""
        if thrall.last_chat_player_name:
            recent_player = self._get_recent_player_pos(thrall.last_chat_player_name)
            if recent_player is not None:
                _, p_pos = recent_player
                p_lm = self.locations.nearest_personal_landmark(
                    p_pos, owner_id=thrall.owner_steam_id
                )
                player_rel_info = describe_relative_position(
                    thrall.current_pos, p_pos, landmark_label=p_lm
                )

        recipe_hint = (
            self.crafting_catalog.build_recipe_hint_for_chat(
                job.prompt,
                inventory=thrall.inventory,
                nearby_objects=thrall.nearby_objects,
            )
            if self.config.allow_thrall_crafting
            else ""
        )

        full_message = build_system_prompt(
            thrall,
            job.prompt,
            location_label=loc_desc,
            nearby_kins=nearby_descriptions,
            known_locations=self.locations.names_for(thrall.owner_steam_id),
            time_of_day=current_time_of_day(),
            dd_addon_active=self.dd_addon_active,
            songweaver_addon_active=self.songweaver_addon_active,
            allow_gathering=self.config.allow_thrall_gathering,
            allow_crafting=self.config.allow_thrall_crafting,
            recipe_hint=recipe_hint,
            player_rel_info=player_rel_info,
        )

        # Client-local privacy mode: API key never leaves the owning player's PC.
        # Send the built prompt to UE5 so the owner's client calls Kindroid directly
        # and returns only the AI reply text via CLIENT_KINDROID_REPLY.
        # Serialized per owner_steam_id so two local-only Kins never overwrite
        # AC_KindroidPlayer's PendingLocalThrallID while a request is in flight.
        if thrall.key_mode == KeyHostingMode.CLIENT_LOCAL:
            req_cmd = OutboxCommand(
                command_type="CLIENT_KINDROID_REQUEST",
                thrall_id=thrall.thrall_id,
                payload={
                    "owner_steam_id": thrall.owner_steam_id,
                    "kin_id": thrall.kin_id,
                    "prompt": full_message,
                },
            )
            await self._dispatch_or_queue_client_local(
                thrall,
                req_cmd,
                source=job.source,
                merged_count=merged_count,
            )
            return None

        pre_queue_wait = max(0.0, time.monotonic() - job.enqueued_mono)
        logger.info(
            "Dispatching %s prompt%s to %s (thrall_id=%s, kin_id=%s)",
            job.source,
            f" (merged={merged_count})" if merged_count > 1 else "",
            thrall.thrall_name,
            thrall.thrall_id,
            thrall.kin_id,
        )

        effective_api_key: str | None = None
        if self.key_vault is not None:
            effective_api_key = self.key_vault.resolve_key(
                owner_id=thrall.owner_steam_id,
                thrall_id=thrall.thrall_id,
                default=self.kindroid.api_key,
            )

        t_call_start = time.monotonic()
        try:
            raw_reply = await self.kindroid.send_message(
                thrall.kin_id, full_message, api_key=effective_api_key
            )
        except KindroidAPIError as exc:
            logger.error(
                "Kindroid call failed for %s (%s) after %.2fs: %s",
                thrall.thrall_name,
                thrall.thrall_id,
                time.monotonic() - t_call_start,
                exc,
            )
            return None
        except Exception:
            logger.exception(
                "Unexpected error calling Kindroid for %s (%s)",
                thrall.thrall_name,
                thrall.thrall_id,
            )
            return None

        call_elapsed = time.monotonic() - t_call_start
        timing = self.kindroid.last_timing_by_kin.get(thrall.kin_id)
        api_sec = timing.api_sec if timing is not None else call_elapsed
        cooldown_sec = timing.cooldown_sec if timing is not None else 0.0
        lock_wait_sec = timing.queue_wait_sec if timing is not None else 0.0
        total_queue_sec = pre_queue_wait + lock_wait_sec
        total_sec = pre_queue_wait + call_elapsed
        logger.info(
            "Kindroid reply for %s in %.2fs (api=%.2fs, queue=%.2fs, cooldown=%.2fs, merged=%d, chars=%d)",
            thrall.thrall_name,
            total_sec,
            api_sec,
            total_queue_sec,
            cooldown_sec,
            merged_count,
            len(raw_reply),
        )

        action = parse_action_response(raw_reply)
        await self.apply_action_command(thrall, action)
        return action

    async def prompt_dispatcher_loop(self) -> None:
        """Consume ready Kin IDs and run one coalescing worker per Kin concurrently."""
        logger.info("Prompt dispatcher loop started.")
        while not self._stop_event.is_set():
            try:
                thrall_id = await asyncio.wait_for(self._prompt_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue

            task = asyncio.create_task(
                self._run_thrall_worker(thrall_id),
                name=f"prompt-worker-{thrall_id}",
            )
            self._in_flight_tasks.add(task)
            task.add_done_callback(self._in_flight_tasks.discard)

        # Drain any in-flight Kindroid calls briefly during shutdown
        if self._in_flight_tasks:
            logger.info(
                "Waiting for %d in-flight Kindroid task(s) to settle...",
                len(self._in_flight_tasks),
            )
            await asyncio.gather(*list(self._in_flight_tasks), return_exceptions=True)

    async def _run_thrall_worker(self, thrall_id: str) -> None:
        """Process coalesced prompt batches for a single Kin sequentially until idle."""
        lock = self._thrall_locks.setdefault(thrall_id, asyncio.Lock())
        try:
            async with lock:
                while not self._stop_event.is_set():
                    batch = self._pop_coalesced_job(thrall_id)
                    if batch is None:
                        break
                    job, merged_count = batch
                    await self.process_prompt_job(job, merged_count=merged_count)
        finally:
            self._prompt_queue.task_done()
            self._scheduled_thralls.discard(thrall_id)
            # Close race window if a new prompt arrived right as the worker exited
            if self._pending_by_thrall.get(thrall_id) and not self._stop_event.is_set():
                if thrall_id not in self._scheduled_thralls:
                    self._scheduled_thralls.add(thrall_id)
                    self._prompt_queue.put_nowait(thrall_id)

    async def drain_prompts(self, *, max_cycles: int = 50) -> int:
        """Process all currently queued (and transitively triggered) prompts synchronously.

        Primarily intended for deterministic simulations and tests.
        """
        processed = 0
        while not self._prompt_queue.empty() and processed < max_cycles:
            thrall_id = self._prompt_queue.get_nowait()
            try:
                batch = self._pop_coalesced_job(thrall_id)
                if batch is not None:
                    job, merged_count = batch
                    await self.process_prompt_job(job, merged_count=merged_count)
                    processed += 1
            finally:
                self._prompt_queue.task_done()
                self._scheduled_thralls.discard(thrall_id)
                if self._pending_by_thrall.get(thrall_id):
                    self._scheduled_thralls.add(thrall_id)
                    self._prompt_queue.put_nowait(thrall_id)
        return processed

    # ------------------------------------------------------------------
    # UE5 Inbox Event Handling
    # ------------------------------------------------------------------

    async def handle_event(self, event: InboxEvent) -> None:
        """Route a single ``InboxEvent`` from ``inbox.json``."""
        etype = event.event_type
        payload = event.payload
        now = self._clock()

        if etype == "KIN_REGISTER":
            reg_record = self._handle_kin_register(event, now)
            if reg_record is not None and self.config.thrall_inventory_slots > 0:
                await self.ipc_bridge.write_commands(
                    [
                        OutboxCommand(
                            command_type="SET_INVENTORY_SLOTS",
                            thrall_id=reg_record.thrall_id,
                            payload={"slots": self.config.thrall_inventory_slots},
                        )
                    ]
                )
        elif etype == "KIN_UNREGISTER":
            self._handle_kin_unregister(event)
        elif etype == "STATE_SYNC":
            self._handle_state_sync(event, now)
            await self._check_pending_partner_poses_on_sync(event, now)
        elif etype == "PLAYER_PROXIMITY_UPDATE":
            await self._handle_player_proximity_update(event)
        elif etype == "PLAYER_CHAT":
            await self._handle_player_chat(event, now)
        elif etype == "COMBAT_ALERT":
            self._handle_combat_alert(event, now)
        elif etype == "CLIENT_KINDROID_REPLY":
            await self._handle_client_kindroid_reply(event)
        elif etype == "PLAYER_CLIENT_ONLINE":
            self._handle_player_presence(event, online=True)
        elif etype == "PLAYER_CLIENT_OFFLINE":
            self._handle_player_presence(event, online=False)
        elif etype == "ADDON_REGISTER":
            self._handle_addon_register(event)
        elif etype == "POSE_EVENT":
            self._handle_pose_event(event, now)
        elif etype == "SPELL_EVENT":
            self._handle_spell_event(event, now)
        elif etype == "TASK_EVENT":
            await self._handle_task_event(event, now)
        else:
            logger.warning("Unhandled inbox event type: %s", etype)

    def _resolve_event_thrall_id(self, event: InboxEvent) -> str | None:
        return event.thrall_id or event.payload.get("thrall_id")

    @staticmethod
    def _parse_inventory_items(raw: Any) -> list[str]:
        """Normalize an inventory payload (list or comma-separated string) into clean item names."""
        if isinstance(raw, list):
            items = [str(x).strip() for x in raw]
        elif isinstance(raw, str):
            items = [part.strip() for part in raw.split(",")]
        else:
            return []
        return [
            item
            for item in items
            if item and not item.startswith("XX_")
        ]

    def _handle_kin_register(self, event: InboxEvent, now: float) -> ThrallRecord | None:
        p = event.payload
        thrall_id = self._resolve_event_thrall_id(event)
        kin_id = str(p.get("kin_id", "")).strip()
        if not thrall_id or not kin_id:
            logger.warning("KIN_REGISTER missing thrall_id or kin_id: %r", event)
            return None

        existing = self.registry.get(thrall_id)
        owner_id = str(
            p.get("owner_steam_id")
            or p.get("owner_id")
            or (existing.owner_steam_id if existing else "")
        ).strip()

        # Deduplicate stale/ghost instances sharing the same (owner, kin_id)
        # (e.g., after rename, server restart, or thrall actor respawn).
        duplicates = self.registry.find_duplicates_for_kin(
            kin_id, owner_id, exclude_thrall_id=thrall_id
        )
        migrated_from = duplicates[0] if (existing is None and duplicates) else None
        base_record = existing or migrated_from

        for dup in duplicates:
            self.registry.remove(dup.thrall_id, persist=False)
            for peer in self.registry.all():
                peer.conversation_turns.pop(dup.thrall_id, None)
                peer.conversation_cooldown_until.pop(dup.thrall_id, None)
            logger.info(
                "Removed duplicate/stale Kin instance %s (%r) replaced by %s (kin_id=%s)",
                dup.thrall_id,
                dup.thrall_name,
                thrall_id,
                kin_id,
            )

        pos_data = p.get("current_pos") or p.get("pos")
        current_pos = (
            Position.model_validate(pos_data)
            if isinstance(pos_data, dict)
            else (
                base_record.current_pos
                if base_record is not None
                else Position(x=0.0, y=0.0, z=0.0)
            )
        )

        raw_mode = str(p.get("mode", base_record.mode.value if base_record else "GUARD")).upper()
        try:
            mode = ThrallMode(raw_mode)
        except ValueError:
            mode = ThrallMode.GUARD

        raw_key_mode = str(p.get("key_mode", "")).strip().upper()
        if raw_key_mode == KeyHostingMode.CLIENT_LOCAL.value or bool(p.get("client_local", False)):
            key_mode = KeyHostingMode.CLIENT_LOCAL
        elif raw_key_mode == KeyHostingMode.SERVER_24_7.value or "client_local" in p:
            key_mode = KeyHostingMode.SERVER_24_7
        elif base_record is not None:
            key_mode = base_record.key_mode
        else:
            key_mode = KeyHostingMode.SERVER_24_7

        raw_api_key = str(p.get("api_key", "")).strip()
        auto_rebind = bool(p.get("auto_rebind", False))
        if "owner_online" in p:
            owner_online = bool(p["owner_online"])
            if owner_id:
                if owner_online:
                    self._online_owners.add(owner_id)
                else:
                    self._online_owners.discard(owner_id)
        elif auto_rebind:
            # Post-restart auto-rebind: keep CLIENT_LOCAL online if the owner has
            # already announced PLAYER_CLIENT_ONLINE in this session (e.g. thrall
            # streamed in after player login); otherwise wait until they log in.
            owner_online = bool(owner_id and owner_id in self._online_owners)
        else:
            owner_online = True
            if owner_id:
                self._online_owners.add(owner_id)

        record = ThrallRecord(
            thrall_id=thrall_id,
            thrall_name=str(
                p.get("thrall_name")
                or (base_record.thrall_name if base_record else f"Thrall-{thrall_id}")
            ),
            kin_id=kin_id,
            owner_steam_id=owner_id,
            key_mode=key_mode,
            owner_online=owner_online,
            mode=mode,
            current_pos=current_pos,
            target_pos=base_record.target_pos if base_record else None,
            target_location_name=base_record.target_location_name if base_record else None,
            equipped_weapon=str(
                p.get("equipped_weapon")
                or (base_record.equipped_weapon if base_record else "Fists")
            ),
            inventory=(
                self._parse_inventory_items(p["inventory"])
                if "inventory" in p
                else (list(base_record.inventory) if base_record else [])
            ),
            nearby_objects=(
                self._parse_inventory_items(p["nearby_objects"])
                if "nearby_objects" in p
                else (list(base_record.nearby_objects) if base_record else [])
            ),
            combat_target=str(
                p.get("combat_target")
                or (base_record.combat_target if base_record else "Hostile")
            ),
            combat_tactics=str(
                p.get("combat_tactics")
                or (base_record.combat_tactics if base_record else "LETHAL")
            ).upper(),
            combat_tactics_target=str(
                p.get("combat_tactics_target")
                if "combat_tactics_target" in p
                else (base_record.combat_tactics_target if base_record else "")
            ).strip(),
            nearby_players_count=int(
                p.get(
                    "nearby_players_count",
                    base_record.nearby_players_count if base_record else 0,
                )
            ),
            is_mounted=bool(
                p.get(
                    "is_mounted",
                    base_record.is_mounted if base_record else False,
                )
            ),
            conversation_turns=dict(base_record.conversation_turns) if base_record else {},
            conversation_cooldown_until=(
                dict(base_record.conversation_cooldown_until) if base_record else {}
            ),
            last_human_chat_ts=base_record.last_human_chat_ts if base_record else 0.0,
            last_active_ts=now,
        )
        self.registry.upsert(record, persist=True)
        if self.key_vault is not None:
            if migrated_from is not None:
                self.key_vault.migrate_thrall_key(
                    migrated_from.thrall_id,
                    record.thrall_id,
                    persist=True,
                )
            if key_mode == KeyHostingMode.CLIENT_LOCAL:
                if not auto_rebind and bool(p.get("revoke_server_key", True)):
                    self.key_vault.remove_key(
                        owner_id=record.owner_steam_id,
                        thrall_id=record.thrall_id,
                        persist=True,
                    )
            elif raw_api_key:
                self.key_vault.set_key(
                    api_key=raw_api_key,
                    owner_id=record.owner_steam_id,
                    thrall_id=record.thrall_id,
                    persist=True,
                )
        logger.info(
            "%s Kin thrall_id=%s name=%r kin_id=%s key_mode=%s owner_online=%s at %s",
            "Auto-rebound" if auto_rebind else "Registered",
            record.thrall_id,
            record.thrall_name,
            record.kin_id,
            record.key_mode.value,
            record.owner_online,
            record.current_pos.format_short(),
        )
        return record

    def _handle_kin_unregister(self, event: InboxEvent) -> None:
        thrall_id = self._resolve_event_thrall_id(event)
        if not thrall_id:
            logger.warning("KIN_UNREGISTER missing thrall_id: %r", event)
            return
        removed = self.registry.remove(thrall_id, persist=False)
        if removed is None:
            logger.info("KIN_UNREGISTER ignored; thrall_id=%s not registered.", thrall_id)
            return
        # Clean up stale conversation counters on remaining thralls
        for peer in self.registry.all():
            peer.conversation_turns.pop(thrall_id, None)
            peer.conversation_cooldown_until.pop(thrall_id, None)
        self.registry.save()
        logger.info(
            "Unregistered Kin thrall_id=%s name=%r",
            removed.thrall_id,
            removed.thrall_name,
        )

    def _handle_state_sync(self, event: InboxEvent, now: float) -> None:
        thrall_id = self._resolve_event_thrall_id(event)
        if not thrall_id:
            return
        thrall = self.registry.get(thrall_id)
        if thrall is None:
            logger.debug("STATE_SYNC for unknown thrall_id=%s ignored.", thrall_id)
            return

        p = event.payload
        if "nearby_players_count" in p:
            thrall.nearby_players_count = max(0, int(p["nearby_players_count"]))

        # Only accept physical UE5 coordinates when the actor is loaded near players
        # (or when force_pos is explicitly requested) so hibernated virtual travel isn't overwritten.
        pos_data = p.get("current_pos") or p.get("pos")
        if isinstance(pos_data, dict) and (
            thrall.nearby_players_count > 0 or bool(p.get("force_pos", False))
        ):
            thrall.current_pos = Position.model_validate(pos_data)

        if "thrall_name" in p and str(p["thrall_name"]).strip():
            new_name = str(p["thrall_name"]).strip()
            if new_name != thrall.thrall_name:
                logger.info(
                    "Renamed Kin %s: %r -> %r",
                    thrall.thrall_id,
                    thrall.thrall_name,
                    new_name,
                )
                thrall.thrall_name = new_name
        if "equipped_weapon" in p and p["equipped_weapon"]:
            thrall.equipped_weapon = str(p["equipped_weapon"])
        if "inventory" in p:
            thrall.inventory = self._parse_inventory_items(p["inventory"])
        if "nearby_objects" in p:
            thrall.nearby_objects = self._parse_inventory_items(p["nearby_objects"])
        if "mode" in p:
            try:
                synced_mode = ThrallMode(str(p["mode"]).upper())
                thrall.mode = synced_mode
                if synced_mode == ThrallMode.FOLLOW:
                    thrall.target_pos = None
                    thrall.target_location_name = None
                    self._pending_gather_after_move.pop(thrall.thrall_id, None)
                    self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
            except ValueError:
                pass
        if "is_mounted" in p:
            thrall.is_mounted = bool(p["is_mounted"])
        if "combat_target" in p and p["combat_target"]:
            thrall.combat_target = str(p["combat_target"])

        thrall.last_active_ts = now
        self.registry.save()

    async def _handle_player_proximity_update(self, event: InboxEvent) -> None:
        thrall_id = self._resolve_event_thrall_id(event)
        if not thrall_id:
            return
        thrall = self.registry.get(thrall_id)
        if thrall is None:
            logger.debug(
                "PLAYER_PROXIMITY_UPDATE for unknown thrall_id=%s ignored.", thrall_id
            )
            return

        p = event.payload
        new_count = max(0, int(p.get("nearby_players_count", p.get("count", 0))))
        prev_count = thrall.nearby_players_count
        thrall.nearby_players_count = new_count
        self.registry.save()

        logger.info(
            "Proximity update for %s (%s): nearby_players %d -> %d",
            thrall.thrall_name,
            thrall.thrall_id,
            prev_count,
            new_count,
        )

        # Player just entered this Kin's sector -> emit single SPAWN_OR_TELEPORT sync packet
        # (never yank a mounted thrall off their horse!)
        if prev_count == 0 and new_count > 0 and not thrall.is_mounted:
            sync_cmd = OutboxCommand(
                command_type="SPAWN_OR_TELEPORT",
                thrall_id=thrall.thrall_id,
                payload={
                    "thrall_name": thrall.thrall_name,
                    "pos": thrall.current_pos.model_dump(),
                    "mode": thrall.mode.value,
                    "equipped_weapon": thrall.equipped_weapon,
                    "combat_target": thrall.combat_target,
                    "target_pos": (
                        thrall.target_pos.model_dump()
                        if thrall.target_pos is not None
                        else None
                    ),
                },
            )
            sync_batch = [sync_cmd]
            if self.config.thrall_inventory_slots > 0:
                sync_batch.append(
                    OutboxCommand(
                        command_type="SET_INVENTORY_SLOTS",
                        thrall_id=thrall.thrall_id,
                        payload={"slots": self.config.thrall_inventory_slots},
                    )
                )
            if thrall.combat_tactics and thrall.combat_tactics != "LETHAL":
                sync_batch.append(
                    OutboxCommand(
                        command_type="SET_TACTICS",
                        thrall_id=thrall.thrall_id,
                        payload={
                            "rule": thrall.combat_tactics,
                            "target": thrall.combat_tactics_target,
                        },
                    )
                )
            await self.ipc_bridge.emit_for_thrall(thrall, sync_batch)
            logger.info(
                "Emitted SPAWN_OR_TELEPORT for %s at %s (mode=%s, weapon=%s)",
                thrall.thrall_name,
                thrall.current_pos.format_short(),
                thrall.mode.value,
                thrall.equipped_weapon,
            )

    @staticmethod
    def _select_name_directed_recipients(
        recipients: list[ThrallRecord],
        message: str,
        *,
        direct_address_only: bool = False,
        speaker_owner_id: str = "",
    ) -> list[ThrallRecord]:
        """Narrow multi-Kin ``PLAYER_CHAT`` when the player clearly addresses one Kin by name.

        1. Direct opening address (e.g. ``"Ashley, hug Clara"`` or ``"Hey Clara: ..."``):
           routes to the directly addressed Kin first unless multiple Kins are jointly
           addressed at the opening (e.g. ``"Ashley and Clara, ..."``).
           If multiple Kins share the exact same name and *speaker_owner_id* matches
           exactly one of them, prefers the speaking player's own Kin.
        2. Single-name mention anywhere in the sentence (only when *direct_address_only*
           is False, e.g. ``"Can Ashley kneel?"``): routes only to that named Kin.
        3. Otherwise returns *recipients* unchanged so group chat still reaches everyone.
        """
        if len(recipients) <= 1 or not message:
            return recipients

        def _name_tokens(rec: ThrallRecord) -> list[str]:
            full = rec.thrall_name.strip()
            if not full:
                return []
            tokens = [full]
            first = full.split()[0]
            if len(first) >= 3 and first.lower() != full.lower():
                tokens.append(first)
            return tokens

        def _disambiguate_same_name(hits: list[ThrallRecord]) -> list[ThrallRecord]:
            if len(hits) <= 1 or not speaker_owner_id.strip():
                return hits
            distinct_names = {r.thrall_name.strip().lower() for r in hits}
            if len(distinct_names) == 1:
                owned = [
                    r for r in hits
                    if r.owner_steam_id.strip() == speaker_owner_id.strip()
                ]
                if len(owned) == 1:
                    return owned
            return hits

        # 1. Check direct opening address (e.g. "Ashley, ...", "Hey Ashley ...")
        prefix_re = r"^\s*(?:(?:hey|hi|hello|yo|ok|okay|please|bitte|hallo|du|sag\s+mal)\b[\s,!.:-]*)*"
        direct_hits: list[ThrallRecord] = []
        joint_address = False
        for rec in recipients:
            for tok in _name_tokens(rec):
                m = re.match(
                    prefix_re + re.escape(tok) + r"(?:\b(?=[\s,:!?\-]|$))",
                    message,
                    flags=re.IGNORECASE,
                )
                if m:
                    tail = message[m.end() :]
                    # Detect joint opening like "Ashley and Clara, ..." / "Ashley & Clara" / "Ashley und Clara"
                    if re.match(r"^\s*(?:and|und|&)\s+", tail, flags=re.IGNORECASE):
                        joint_address = True
                    direct_hits.append(rec)
                    break

        if not joint_address:
            direct_hits = _disambiguate_same_name(direct_hits)
            if len(direct_hits) == 1:
                return direct_hits

        if direct_address_only or joint_address:
            return recipients

        # 2. Check whole-word mention anywhere in message (broadcast multi-Kin chat only)
        mentioned: list[ThrallRecord] = []
        for rec in recipients:
            for tok in _name_tokens(rec):
                if re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", message, flags=re.IGNORECASE):
                    mentioned.append(rec)
                    break

        mentioned = _disambiguate_same_name(mentioned)
        if len(mentioned) == 1:
            return mentioned

        return recipients

    async def _handle_player_chat(self, event: InboxEvent, now: float) -> None:
        p = event.payload
        player_name = str(p.get("player_name", "Exile"))
        message = str(p.get("message", p.get("text", ""))).strip()
        if not message:
            return

        # Songweaver player trigger (!sing <Song Name or Lyrics>, /sing, ♪, [SING: ...])
        if self.songweaver_addon_active:
            song_query = extract_player_sing_query(message)
            if song_query:
                await self._handle_player_songweave(
                    event=event,
                    player_name=player_name,
                    song_query=song_query,
                    now=now,
                )
                return

        # In-game personal landmark chat commands (!landmark <Name>, !landmarks, !dellandmark <Name>)
        lm_cmd = self._extract_landmark_command(message)
        if lm_cmd is not None:
            await self._handle_player_landmark_command(
                event=event,
                player_name=player_name,
                action_kind=lm_cmd[0],
                arg=lm_cmd[1],
            )
            return

        recipients: list[ThrallRecord] = []
        explicit_id = self._resolve_event_thrall_id(event)
        player_pos: Position | None = None
        if isinstance(p.get("pos"), dict):
            try:
                player_pos = Position.model_validate(p["pos"])
                self._record_player_pos(player_name, player_pos, now)
            except Exception:
                player_pos = None

        if explicit_id:
            target = self.registry.get(explicit_id)
            if target is not None:
                recipients.append(target)
        elif player_pos is not None:
            radius = float(p.get("radius", self.config.kin_chat_radius_units))
            recipients = [
                rec for rec, _ in self.registry.find_nearby(player_pos, radius)
            ]
        else:
            recipients = [
                rec for rec in self.registry.all() if rec.nearby_players_count > 0
            ]

        if not recipients:
            logger.info(
                "PLAYER_CHAT from %r ignored: no matching registered thrall (thrall_id=%r).",
                player_name,
                explicit_id,
            )
            return

        speaker_owner_id = str(p.get("owner_steam_id") or p.get("owner_id") or "").strip()
        if self.config.name_directed_chat:
            if explicit_id and len(recipients) == 1:
                target = recipients[0]
                nearby_peers = self.registry.find_nearby(
                    target.current_pos,
                    self.config.kin_chat_radius_units,
                    exclude_thrall_id=target.thrall_id,
                    only_online=True,
                )
                if nearby_peers:
                    cohort = [target] + [peer for peer, _ in nearby_peers]
                    selected = self._select_name_directed_recipients(
                        cohort,
                        message,
                        direct_address_only=True,
                        speaker_owner_id=speaker_owner_id,
                    )
                    if target not in selected:
                        # Still keep target's metadata fresh, just don't talk over the addressed Kin
                        if "inventory" in p:
                            target.inventory = self._parse_inventory_items(p["inventory"])
                        if "equipped_weapon" in p and p["equipped_weapon"]:
                            target.equipped_weapon = str(p["equipped_weapon"])
                        if "thrall_name" in p and p["thrall_name"]:
                            target.thrall_name = str(p["thrall_name"]).strip()
                        target.last_chat_player_name = player_name
                        self.registry.save()
                        logger.info(
                            "Name-directed PLAYER_CHAT from %r addressed %s (deferred %s)",
                            player_name,
                            ", ".join(r.thrall_name for r in selected),
                            target.thrall_name,
                        )
                        return
            elif len(recipients) > 1:
                selected = self._select_name_directed_recipients(
                    recipients,
                    message,
                    speaker_owner_id=speaker_owner_id,
                )
                if len(selected) < len(recipients):
                    skipped = [r.thrall_name for r in recipients if r not in selected]
                    logger.info(
                        "Name-directed PLAYER_CHAT from %r -> %s (deferred %s)",
                        player_name,
                        ", ".join(r.thrall_name for r in selected),
                        ", ".join(skipped),
                    )
                    recipients = selected

        for thrall in recipients:
            if not thrall.is_online:
                logger.info(
                    "Ignoring PLAYER_CHAT from %r for offline CLIENT_LOCAL Kin %s (%s, owner=%r)",
                    player_name,
                    thrall.thrall_name,
                    thrall.thrall_id,
                    thrall.owner_steam_id,
                )
                continue
            if "inventory" in p:
                thrall.inventory = self._parse_inventory_items(p["inventory"])
            if "equipped_weapon" in p and p["equipped_weapon"]:
                thrall.equipped_weapon = str(p["equipped_weapon"])
            if "thrall_name" in p and p["thrall_name"]:
                thrall.thrall_name = str(p["thrall_name"]).strip()
            thrall.last_human_chat_ts = now
            thrall.last_chat_player_name = player_name
            # Human speaking breaks AI-to-AI anti-loop caps for this thrall
            self._reset_all_pairs_for_thrall(thrall)
            self.enqueue_prompt(
                thrall.thrall_id,
                f'[Local player {player_name} says]: "{message}"',
                source="player_chat",
            )
        self.registry.save()

    @staticmethod
    def _extract_landmark_command(message: str) -> tuple[str, str] | None:
        """Parse instant player landmark chat commands (!landmark / !landmarks / !dellandmark)."""
        text = message.strip()
        if not text or text[0] not in ("!", "/"):
            return None
        m_list = re.match(
            r"^[!/](?:landmarks|orte|wegpunkte)\s*$",
            text,
            re.IGNORECASE,
        )
        if m_list:
            return ("list", "")
        m_del = re.match(
            r"^[!/](?:dellandmark|deletelandmark|rmlandmark|unmark|delort|delwegpunkt)\s+(.+)$",
            text,
            re.IGNORECASE,
        )
        if m_del:
            return ("delete", m_del.group(1).strip())
        m_save = re.match(
            r"^[!/](?:landmark|saveplace|mark|pin|ort|wegpunkt)\s+(.+)$",
            text,
            re.IGNORECASE,
        )
        if m_save:
            return ("save", m_save.group(1).strip())
        return None

    async def _handle_player_landmark_command(
        self,
        *,
        event: InboxEvent,
        player_name: str,
        action_kind: str,
        arg: str,
    ) -> None:
        """Execute !landmark / !landmarks / !dellandmark directly in the bridge (0 API calls)."""
        p = event.payload
        dedup_key = (player_name.strip().lower(), f"{action_kind}:{arg.strip().lower()}")
        mono_now = time.monotonic()
        for k in [k for k, ts in self._recent_landmark_cmds.items() if mono_now - ts > 5.0]:
            self._recent_landmark_cmds.pop(k, None)
        last_seen = self._recent_landmark_cmds.get(dedup_key)
        if last_seen is not None and (mono_now - last_seen) < 3.0:
            return
        self._recent_landmark_cmds[dedup_key] = mono_now

        anchor_thrall: ThrallRecord | None = None
        explicit_id = self._resolve_event_thrall_id(event)
        if explicit_id:
            anchor_thrall = self.registry.get(explicit_id)

        pos: Position | None = None
        if isinstance(p.get("pos"), dict):
            try:
                pos = Position.model_validate(p["pos"])
            except Exception:
                pos = None
        if anchor_thrall is None:
            if pos is not None:
                near = self.registry.find_nearby(pos, self.config.kin_chat_radius_units)
                if near:
                    anchor_thrall = near[0][0]
            if anchor_thrall is None:
                candidates = [rec for rec in self.registry.all() if rec.nearby_players_count > 0]
                if candidates:
                    anchor_thrall = candidates[0]

        if anchor_thrall is None:
            logger.info(
                "Landmark command %s %r from %r ignored: no nearby registered Kin.",
                action_kind,
                arg,
                player_name,
            )
            return

        effective_pos = pos or anchor_thrall.current_pos
        owner_id = str(p.get("owner_steam_id") or anchor_thrall.owner_steam_id or "").strip()

        if action_kind == "save":
            ok, res = self.locations.set_personal(owner_id, arg, effective_pos)
            if ok:
                reply = (
                    f"Saved landmark '{res}' at {effective_pos.format_short()}. "
                    f"You can ask me to go to {res} anytime!"
                )
                logger.info(
                    "Player %r saved personal landmark %r for owner=%r at %s via %s",
                    player_name,
                    res,
                    owner_id,
                    effective_pos.format_short(),
                    anchor_thrall.thrall_name,
                )
            else:
                reply = res
        elif action_kind == "delete":
            removed = self.locations.remove_personal(owner_id, arg)
            if removed is not None:
                reply = f"Removed landmark '{removed}'."
                logger.info(
                    "Player %r removed personal landmark %r for owner=%r via %s",
                    player_name,
                    removed,
                    owner_id,
                    anchor_thrall.thrall_name,
                )
            else:
                reply = f"No saved landmark matching '{arg}' found. Type !landmarks to list yours."
        else:
            places = self.locations.personal_landmarks(owner_id)
            if not places:
                reply = (
                    "No personal landmarks saved yet. Stand near me and type "
                    "!landmark <Name> (e.g. !landmark Iron Mine) to save this spot."
                )
            else:
                entries = [
                    f"{name} ({effective_pos.distance_to(lpos) / 100.0:.0f}m)"
                    for name, lpos in places.items()
                ]
                reply = "Saved landmarks: " + ", ".join(entries[:12])
                if len(entries) > 12:
                    reply += f" (+{len(entries) - 12} more)"

        await self.ipc_bridge.write_commands(
            [
                OutboxCommand(
                    command_type="LOCAL_CHAT",
                    thrall_id=anchor_thrall.thrall_id,
                    payload={
                        "thrall_name": anchor_thrall.thrall_name,
                        "message": reply,
                        "pos": effective_pos.model_dump(),
                    },
                )
            ]
        )

    def _handle_spell_event(self, event: InboxEvent, now: float) -> None:
        """Log optional execution feedback reported by Kinthrall_Songweaver."""
        p = event.payload
        status = str(p.get("status", "")).strip().upper()
        caster = str(p.get("caster_name", "")).strip()
        effect = str(p.get("effect_type", "")).strip()
        logger.info(
            "SPELL_EVENT status=%s caster=%r effect=%r thrall_id=%r",
            status,
            caster,
            effect,
            event.thrall_id,
        )

    async def _handle_player_songweave(
        self,
        *,
        event: InboxEvent,
        player_name: str,
        song_query: str,
        now: float,
    ) -> None:
        """Resolve a player's !sing command via Songweaver and notify all nearby Kins."""
        p = event.payload
        dedup_key = (player_name.strip().lower(), song_query.strip().lower())
        mono_now = time.monotonic()
        for k in [k for k, ts in self._recent_player_sings.items() if mono_now - ts > 5.0]:
            self._recent_player_sings.pop(k, None)
        last_seen = self._recent_player_sings.get(dedup_key)
        if last_seen is not None and (mono_now - last_seen) < 3.0:
            logger.debug(
                "Skipping duplicate player !sing mirror from %r (%r)",
                player_name,
                song_query,
            )
            return
        self._recent_player_sings[dedup_key] = mono_now

        caster_pos: Position | None = None
        if isinstance(p.get("pos"), dict):
            caster_pos = Position.model_validate(p["pos"])
        explicit_id = self._resolve_event_thrall_id(event)
        anchor_thrall = self.registry.get(explicit_id) if explicit_id else None
        if caster_pos is None and anchor_thrall is not None:
            caster_pos = anchor_thrall.current_pos

        if caster_pos is not None:
            radius = float(p.get("radius", self.config.kin_chat_radius_units))
            nearby_kins = [
                rec for rec, _ in self.registry.find_nearby(caster_pos, radius, only_online=True)
            ]
        else:
            nearby_kins = [
                rec for rec in self.registry.all() if rec.is_online and rec.nearby_players_count > 0
            ]
            if anchor_thrall is not None and anchor_thrall.is_online and anchor_thrall not in nearby_kins:
                nearby_kins.append(anchor_thrall)

        anchor_tid = anchor_thrall.thrall_id if anchor_thrall is not None else (
            nearby_kins[0].thrall_id if nearby_kins else "PLAYER"
        )
        effective_pos = caster_pos or (
            nearby_kins[0].current_pos if nearby_kins else Position(x=0.0, y=0.0, z=0.0)
        )

        caster_style: str = "lute"
        if "player_inventory" in p:
            inv_items = self._parse_inventory_items(p["player_inventory"])
            detected = get_caster_style(inv_items)
            if detected is None and self.config.songweaver_require_player_lute:
                await self._emit_songweaver_system_note(
                    anchor_tid,
                    effective_pos,
                    f"*{player_name} hums a few notes, but without a Songweaver's Lute or Resonance Stone the weave stays silent.*",
                )
                return
            if detected is not None:
                caster_style = detected
        elif p.get("player_has_lute") is False and self.config.songweaver_require_player_lute:
            await self._emit_songweaver_system_note(
                anchor_tid,
                effective_pos,
                f"*{player_name} tries to catch the weave, but needs a Songweaver's Lute in their pack.*",
            )
            return

        caster_key = f"player:{player_name.strip().lower()}"
        rem_cd = self.songweaver.check_cooldown(caster_key, is_kin=False)
        if rem_cd > 0.0:
            logger.info(
                "Songweaver player cooldown active for %r (%.1fs left); skipping %r",
                player_name,
                rem_cd,
                song_query,
            )
            return

        nearby_objects: list[str] = []
        for k in nearby_kins:
            for obj in k.nearby_objects:
                if obj not in nearby_objects:
                    nearby_objects.append(obj)

        sw_owner_id = (
            anchor_thrall.owner_steam_id
            if anchor_thrall is not None
            else (nearby_kins[0].owner_steam_id if nearby_kins else None)
        )
        outcome = await self.songweaver.adjudicate_song(
            caster_key=caster_key,
            caster_name=player_name,
            song_query=song_query,
            caster_style="resonance" if caster_style == "resonance" else "lute",
            location_label=self.locations.describe_position(effective_pos, owner_id=sw_owner_id),
            time_of_day=current_time_of_day(),
            nearby_allies=[k.thrall_name for k in nearby_kins],
            nearby_objects=nearby_objects,
            known_locations=self.locations.names_for(sw_owner_id),
        )

        await self._broadcast_spell_outcome(
            outcome=outcome,
            caster_type="PLAYER",
            caster_id=player_name,
            anchor_thrall_id=anchor_tid,
            caster_pos=effective_pos,
            notify_kins=nearby_kins,
            now=now,
            owner_id=sw_owner_id,
        )

    async def _emit_songweaver_system_note(
        self,
        anchor_thrall_id: str,
        pos: Position,
        message: str,
    ) -> None:
        cmd = OutboxCommand(
            command_type="LOCAL_CHAT",
            thrall_id=anchor_thrall_id,
            payload={
                "thrall_name": "The Weave",
                "message": message,
                "pos": pos.model_dump(),
            },
        )
        await self.ipc_bridge.write_commands([cmd])

    async def _broadcast_spell_outcome(
        self,
        *,
        outcome: SpellOutcome,
        caster_type: str,
        caster_id: str,
        anchor_thrall_id: str,
        caster_pos: Position,
        notify_kins: list[ThrallRecord],
        now: float,
        owner_id: str | None = None,
    ) -> list[OutboxCommand]:
        """Emit LOCAL_CHAT narration + CAST_SPELL commands to UE5 and notify nearby Kins."""
        out_cmds: list[OutboxCommand] = [
            OutboxCommand(
                command_type="LOCAL_CHAT",
                thrall_id=anchor_thrall_id,
                payload={
                    "thrall_name": "The Weave",
                    "message": f"*{outcome.narration}*",
                    "pos": caster_pos.model_dump(),
                },
            )
        ]

        teleported_to: tuple[str, Position] | None = None
        for eff in outcome.effects:
            dest_pos_dict = {"x": 0.0, "y": 0.0, "z": 0.0}
            if eff.effect_type == "TELEPORT_PARTY" and eff.extra_param:
                resolved_loc = self.locations.resolve(eff.extra_param, owner_id=owner_id)
                if resolved_loc is not None:
                    loc_name, loc_pos = resolved_loc
                    eff.extra_param = loc_name
                    eff.dest_x, eff.dest_y, eff.dest_z = loc_pos.x, loc_pos.y, loc_pos.z
                    dest_pos_dict = loc_pos.model_dump()
                    teleported_to = (loc_name, loc_pos)
                else:
                    # Unknown landmark — never emit a zero-coord teleport
                    eff.effect_type = "VFX_ONLY"
                    eff.extra_param = ""

            out_cmds.append(
                OutboxCommand(
                    command_type="CAST_SPELL",
                    thrall_id=anchor_thrall_id,
                    payload={
                        "caster_type": caster_type,
                        "caster_name": outcome.caster_name,
                        "caster_id": caster_id,
                        "effect_type": eff.effect_type,
                        "radius_m": eff.radius_m,
                        "magnitude": eff.magnitude,
                        "target_filter": eff.target_filter,
                        "vfx_key": eff.vfx_key,
                        "sound_cue": eff.sound_cue,
                        "extra_param": eff.extra_param,
                        "pos": caster_pos.model_dump(),
                        "dest_pos": dest_pos_dict,
                    },
                )
            )

        await self.ipc_bridge.write_commands(out_cmds)

        # If the song teleported the party, sync nearby Kins' registry positions immediately
        if teleported_to is not None:
            dest_name, dest_pos = teleported_to
            for kin in notify_kins:
                if kin.is_online:
                    kin.current_pos = dest_pos.model_copy()
                    kin.target_pos = None
                    kin.target_location_name = None
            if caster_type == "THRALL":
                caster_kin = self.registry.get(caster_id)
                if caster_kin is not None:
                    caster_kin.current_pos = dest_pos.model_copy()
                    caster_kin.target_pos = None
                    caster_kin.target_location_name = None

        # Feed the song + vivid side-effect straight into EVERY nearby connected Kin!
        side_clause = f" Side effect felt nearby: {outcome.side_effect_note}" if outcome.side_effect_note else ""
        tp_clause = f" The entire party was magically whisked straight to {teleported_to[0]}!" if teleported_to else ""
        event_text = (
            f'[SPELLSONG EVENT]: {outcome.caster_name} sang "{outcome.song_query}". '
            f"{outcome.narration}{tp_clause}{side_clause} "
            "React naturally in character to the music and what just happened."
        )
        for kin in notify_kins:
            if not kin.is_online:
                continue
            if caster_type == "PLAYER":
                kin.last_human_chat_ts = now
                kin.last_chat_player_name = outcome.caster_name
                self._reset_all_pairs_for_thrall(kin)
            self.enqueue_prompt(kin.thrall_id, event_text, source="spellsong")

        if notify_kins:
            self.registry.save()
        return out_cmds

    def _handle_combat_alert(self, event: InboxEvent, now: float) -> None:
        thrall_id = self._resolve_event_thrall_id(event)
        if not thrall_id:
            return
        thrall = self.registry.get(thrall_id)
        if thrall is None:
            return

        p = event.payload
        if "inventory" in p:
            thrall.inventory = self._parse_inventory_items(p["inventory"])
        if "equipped_weapon" in p and p["equipped_weapon"]:
            thrall.equipped_weapon = str(p["equipped_weapon"])
        if "nearby_players_count" in p:
            thrall.nearby_players_count = max(0, int(p["nearby_players_count"]))
        pos_data = p.get("current_pos") or p.get("pos")
        if isinstance(pos_data, dict):
            try:
                thrall.current_pos = Position.model_validate(pos_data)
            except Exception:
                pass

        alert_kind = str(p.get("alert_kind", p.get("kind", ""))).strip().upper()
        attacker = str(p.get("attacker", "")).strip()
        raw_hp = p.get("hp_percent", p.get("hp"))
        hp_pct: float | None = None
        if raw_hp is not None:
            try:
                hp_pct = float(raw_hp)
            except (TypeError, ValueError):
                hp_pct = None

        raw_enemies = p.get("nearby_enemies", [])
        if isinstance(raw_enemies, str):
            enemies = [e.strip() for e in raw_enemies.split(",") if e.strip()]
        elif isinstance(raw_enemies, list):
            enemies = [str(e).strip() for e in raw_enemies if str(e).strip()]
        else:
            enemies = []
        details = str(p.get("details", "")).strip()

        thrall.last_active_ts = now
        self.registry.save()

        if not self.config.enable_combat_alerts or not thrall.is_online:
            return

        # Classify urgency so Boss/Named sightings and Low-HP emergencies aren't swallowed
        # by normal hit-throttling, while repeated hits in the same brawl stay calm.
        enemies_blob = " ".join([attacker, *enemies, details]).upper()
        is_low_hp = alert_kind == "LOW_HP" or (
            hp_pct is not None and hp_pct <= self.config.combat_low_hp_threshold
        )
        is_priority_sighting = alert_kind in ("BOSS_SPOTTED", "NAMED_SPOTTED") or any(
            marker in enemies_blob for marker in ("[BOSS]", "[3-SKULL]", "[T4", "[NAMED")
        )
        sig = f"{alert_kind}|{attacker.lower()}|{','.join(sorted(e.lower() for e in enemies[:6]))}"
        last_ts = self._last_combat_alert_ts.get(thrall.thrall_id, 0.0)
        last_sig = self._last_combat_alert_sig.get(thrall.thrall_id, "")
        elapsed = now - last_ts

        allow_dispatch = False
        if is_low_hp and now >= self._low_hp_alerted_until.get(thrall.thrall_id, 0.0):
            allow_dispatch = True
            self._low_hp_alerted_until[thrall.thrall_id] = now + 60.0
        elif is_priority_sighting and sig != last_sig and elapsed >= 8.0:
            allow_dispatch = True
        elif elapsed >= self.config.combat_alert_cooldown_sec:
            allow_dispatch = True

        if not allow_dispatch:
            logger.debug(
                "Throttled COMBAT_ALERT for %s (elapsed=%.1fs, sig=%r)",
                thrall.thrall_name,
                elapsed,
                sig,
            )
            return

        self._last_combat_alert_ts[thrall.thrall_id] = now
        self._last_combat_alert_sig[thrall.thrall_id] = sig

        if alert_kind in ("SPOTTED", "BOSS_SPOTTED", "NAMED_SPOTTED"):
            lead = (
                f"[COMBAT ALERT — ENEMIES SPOTTED AHEAD]: {attacker or 'Hostiles'} detected nearby."
            )
        elif is_low_hp:
            lead = f"[COMBAT ALERT — LOW HP]: Wounded while fighting {attacker or 'enemies'}!"
        else:
            lead = f"[COMBAT ALERT]: Under attack by {attacker or 'Unknown enemy'}."

        parts = [lead]
        if hp_pct is not None:
            parts.append(f"Your HP: {hp_pct:.0f}%.")
        if enemies:
            parts.append(f"Nearby hostiles: {', '.join(enemies[:8])}.")
        if details:
            parts.append(details)

        caster_style = (
            get_caster_style((thrall.equipped_weapon, *thrall.inventory))
            if self.songweaver_addon_active
            else None
        )
        magic_clause = (
            " or sing a spell ([SING: ...], e.g. heal/sleep/lightning)"
            if caster_style is not None
            else ""
        )
        parts.append(
            "Decide in character how to respond: swap weapon ([EQUIP: ...]), set stance "
            "([TARGET: Hostile|Passive|Clear]), set real-time combat rules "
            "([TACTICS: LETHAL | KO_NAMED | KO_TARGET | Name | FOCUS | Name | AVOID_BOSS])"
            f"{magic_clause}, or warn your allies."
        )

        self.enqueue_prompt(thrall.thrall_id, " ".join(parts), source="combat_alert")
        logger.info(
            "Queued COMBAT_ALERT (%s) for %s: attacker=%r hp=%s enemies=%r",
            alert_kind or "COMBAT",
            thrall.thrall_name,
            attacker,
            f"{hp_pct:.0f}%" if hp_pct is not None else "?",
            enemies[:4],
        )

    async def _handle_task_event(self, event: InboxEvent, now: float) -> None:
        """Handle autonomous task lifecycle callbacks (ARRIVED / GATHER_COMPLETE) from UE5."""
        thrall_id = self._resolve_event_thrall_id(event)
        if not thrall_id:
            return
        thrall = self.registry.get(thrall_id)
        if thrall is None:
            return

        p = event.payload
        reason = str(p.get("reason") or p.get("task") or "").strip().upper()
        detail = str(p.get("detail") or "").strip()

        # Sync latest inventory/nearby_objects if bundled on the event
        if "inventory" in p:
            thrall.inventory = self._parse_inventory_items(p["inventory"])
        if "nearby_objects" in p:
            thrall.nearby_objects = self._parse_inventory_items(p["nearby_objects"])

        if reason == "ARRIVED":
            dest_name = (
                thrall.target_location_name
                or detail
                or self.locations.describe_position(
                    thrall.current_pos, owner_id=thrall.owner_steam_id
                )
            )
            thrall.target_pos = None
            thrall.target_location_name = None
            self.registry.save()

            # Fast-path: if [PARTNER_POSE:] triggered an auto-walk to a distant companion, execute it on arrival!
            if thrall.thrall_id in self._pending_partner_pose_after_move:
                await self._resolve_pending_partner_pose_on_arrival(thrall, now)
                return

            # Fast-path: if [MOVE: Landmark] + [GATHER: X] were chained in one reply, start gathering immediately!
            queued = self._pending_gather_after_move.pop(thrall.thrall_id, None)
            if queued is not None and self.config.allow_thrall_gathering:
                cat, tool_name = queued
                logger.info(
                    "Chained gather starting for %s (%s) on arrival at %s: %s (%s)",
                    thrall.thrall_name,
                    thrall.thrall_id,
                    dest_name,
                    cat,
                    tool_name,
                )
                await self.ipc_bridge.write_commands(
                    [
                        OutboxCommand(
                            command_type="GATHER_RESOURCE",
                            thrall_id=thrall.thrall_id,
                            payload={"category": cat, "tool_name": tool_name},
                        )
                    ]
                )
                return

            if not self.config.allow_autonomous_task_callbacks or not thrall.is_online:
                return
            last_cb = self._last_task_callback_ts.get(thrall.thrall_id, 0.0)
            if (now - last_cb) < self.config.task_callback_cooldown_sec:
                return
            self._last_task_callback_ts[thrall.thrall_id] = now
            self.enqueue_prompt(
                thrall.thrall_id,
                (
                    f"[Autonomous Event: You arrived at {dest_name}. Check your NearbyObjects and Inv, "
                    "and decide your next step (e.g. [GATHER: ...], [STORE: ...], [TAKE: ...], [CRAFT: ...], or relax).]"
                ),
                source="task_arrived",
            )
            return

        if reason == "GATHER_COMPLETE":
            if not self.config.allow_autonomous_task_callbacks or not thrall.is_online:
                return
            last_cb = self._last_task_callback_ts.get(thrall.thrall_id, 0.0)
            if (now - last_cb) < self.config.task_callback_cooldown_sec:
                return
            self._last_task_callback_ts[thrall.thrall_id] = now
            res_label = detail or "resources"
            self.enqueue_prompt(
                thrall.thrall_id,
                (
                    f"[Autonomous Event: You finished gathering {res_label} (backpack full or no more reachable nodes nearby). "
                    "Check your Inv and Landmarks to decide what to do next (e.g. return home with [MOVE: Landmark], "
                    "[STORE: ...], or [CRAFT: ...]).]"
                ),
                source="task_gather_complete",
            )

    @staticmethod
    def _client_local_owner_key(thrall: ThrallRecord) -> str:
        return thrall.owner_steam_id.strip() or thrall.thrall_id

    async def _dispatch_or_queue_client_local(
        self,
        thrall: ThrallRecord,
        req_cmd: OutboxCommand,
        *,
        source: str,
        merged_count: int = 1,
    ) -> bool:
        """Emit a ``CLIENT_KINDROID_REQUEST`` immediately if the owner is idle, else queue it."""
        owner_key = self._client_local_owner_key(thrall)
        now = self._clock()

        active = self._client_local_in_flight.get(owner_key)
        if active is not None and (now - active[1]) >= self._client_local_timeout_sec:
            logger.warning(
                "CLIENT_LOCAL request for thrall_id=%s on owner=%r timed out after %.0fs; releasing slot.",
                active[0],
                owner_key,
                now - active[1],
            )
            self._client_local_in_flight.pop(owner_key, None)
            active = None

        if active is None:
            self._client_local_in_flight[owner_key] = (thrall.thrall_id, now)
            await self.ipc_bridge.write_commands([req_cmd])
            logger.info(
                "Delegated %s prompt (merged=%d) to CLIENT_LOCAL owner=%r for %s (thrall_id=%s, kin_id=%s)",
                source,
                merged_count,
                thrall.owner_steam_id,
                thrall.thrall_name,
                thrall.thrall_id,
                thrall.kin_id,
            )
            return True

        queue = self._client_local_queue.setdefault(owner_key, [])
        if len(queue) >= self._client_local_max_queue:
            queue.pop(0)
        queue.append((req_cmd, source))
        logger.info(
            "Queued %s CLIENT_LOCAL prompt for %s (%s) behind in-flight %s on owner=%r (queued=%d)",
            source,
            thrall.thrall_name,
            thrall.thrall_id,
            active[0],
            thrall.owner_steam_id,
            len(queue),
        )
        return False

    async def _release_and_flush_client_local(self, owner_key: str) -> bool:
        """Release *owner_key*'s in-flight CLIENT_LOCAL slot and dispatch the next queued request."""
        self._client_local_in_flight.pop(owner_key, None)
        queue = self._client_local_queue.get(owner_key)
        if not queue:
            self._client_local_queue.pop(owner_key, None)
            return False

        now = self._clock()
        while queue:
            next_cmd, next_source = queue.pop(0)
            next_thrall = self.registry.get(next_cmd.thrall_id)
            if (
                next_thrall is None
                or not next_thrall.is_online
                or next_thrall.key_mode != KeyHostingMode.CLIENT_LOCAL
            ):
                continue
            self._client_local_in_flight[owner_key] = (next_thrall.thrall_id, now)
            if not queue:
                self._client_local_queue.pop(owner_key, None)
            await self.ipc_bridge.write_commands([next_cmd])
            logger.info(
                "Dispatched queued %s CLIENT_LOCAL prompt to owner=%r for %s (thrall_id=%s, kin_id=%s, remaining=%d)",
                next_source,
                next_thrall.owner_steam_id,
                next_thrall.thrall_name,
                next_thrall.thrall_id,
                next_thrall.kin_id,
                len(self._client_local_queue.get(owner_key, ())),
            )
            return True

        self._client_local_queue.pop(owner_key, None)
        return False

    async def flush_timed_out_client_local_requests(self) -> int:
        """Release any stuck CLIENT_LOCAL slots past ``_client_local_timeout_sec`` and flush queues."""
        now = self._clock()
        expired = [
            (owner_key, tid, now - sent_ts)
            for owner_key, (tid, sent_ts) in list(self._client_local_in_flight.items())
            if (now - sent_ts) >= self._client_local_timeout_sec
        ]
        for owner_key, tid, elapsed in expired:
            logger.warning(
                "CLIENT_LOCAL request for thrall_id=%s on owner=%r timed out after %.0fs; flushing next queued request.",
                tid,
                owner_key,
                elapsed,
            )
            await self._release_and_flush_client_local(owner_key)
        return len(expired)

    async def _handle_client_kindroid_reply(self, event: InboxEvent) -> None:
        """Process a raw Kindroid reply returned by a CLIENT_LOCAL player's UE5 client."""
        thrall_id = self._resolve_event_thrall_id(event)
        if not thrall_id:
            return
        thrall = self.registry.get(thrall_id)
        if thrall is None:
            logger.warning("CLIENT_KINDROID_REPLY for unknown thrall_id=%s ignored.", thrall_id)
            return

        owner_key = self._client_local_owner_key(thrall)
        raw_reply = str(event.payload.get("reply", event.payload.get("message", ""))).strip()
        if not raw_reply:
            logger.warning("Empty CLIENT_KINDROID_REPLY for %s (%s) ignored.", thrall.thrall_name, thrall_id)
            await self._release_and_flush_client_local(owner_key)
            return

        # Unwrap JSON-encoded Kindroid responses (matching KindroidClient._extract_reply_text)
        if (raw_reply.startswith("{") and raw_reply.endswith("}")) or (
            raw_reply.startswith('"') and raw_reply.endswith('"')
        ):
            try:
                parsed = json.loads(raw_reply, strict=False)
                if isinstance(parsed, str):
                    raw_reply = parsed.strip()
                elif isinstance(parsed, dict):
                    for key in ("reply", "message", "response", "text", "content"):
                        val = parsed.get(key)
                        if isinstance(val, str) and val.strip():
                            raw_reply = val.strip()
                            break
            except ValueError:
                pass

        logger.info(
            "Received CLIENT_KINDROID_REPLY (%d chars) for %s (%s)",
            len(raw_reply),
            thrall.thrall_name,
            thrall.thrall_id,
        )
        try:
            action = parse_action_response(raw_reply)
            await self.apply_action_command(thrall, action)
        finally:
            await self._release_and_flush_client_local(owner_key)

    def _handle_player_presence(self, event: InboxEvent, *, online: bool) -> None:
        """Toggle owner_online on all CLIENT_LOCAL Kins when a player joins or closes the game."""
        owner_id = str(
            event.payload.get("owner_steam_id")
            or event.payload.get("owner_id")
            or event.payload.get("player_name")
            or ""
        ).strip()
        if not owner_id:
            logger.warning("PLAYER_CLIENT_%s missing owner_steam_id", "ONLINE" if online else "OFFLINE")
            return

        if online:
            self._online_owners.add(owner_id)
        else:
            self._online_owners.discard(owner_id)
            self._client_local_in_flight.pop(owner_id, None)
            self._client_local_queue.pop(owner_id, None)

        matching = self.registry.find_by_owner(owner_id)
        changed = 0
        for thrall in matching:
            if thrall.key_mode != KeyHostingMode.CLIENT_LOCAL:
                continue
            if thrall.owner_online != online:
                thrall.owner_online = online
                changed += 1
        if changed:
            self.registry.save()
            logger.info(
                "Player %r is now %s -> updated %d CLIENT_LOCAL Kin(s)",
                owner_id,
                "ONLINE" if online else "OFFLINE",
                changed,
            )
        else:
            logger.info(
                "Player %r is now %s (matched %d Kin(s), no state change)",
                owner_id,
                "ONLINE" if online else "OFFLINE",
                len(matching),
            )

    def _handle_addon_register(self, event: InboxEvent) -> None:
        """Activate an optional companion mod (e.g. Kinthrall_DeviousDesires)."""
        addon_id = str(
            event.payload.get("addon_id")
            or event.payload.get("addon")
            or event.payload.get("name")
            or ""
        ).strip().lower()
        version = str(event.payload.get("version", "")).strip()
        if not addon_id:
            logger.warning("ADDON_REGISTER missing addon_id: %r", event)
            return
        self.active_addons.add(addon_id)
        self._save_persisted_addons()
        logger.info(
            "Registered optional addon %r%s (active_addons=%s)",
            addon_id,
            f" v{version}" if version else "",
            sorted(self.active_addons),
        )

    @staticmethod
    def _short_owner_label(owner_steam_id: str) -> str:
        clean = owner_steam_id.strip()
        if not clean:
            return "another player"
        return clean.split("#", 1)[0].strip() or clean

    def _format_companion_spatial(
        self,
        observer: ThrallRecord,
        peer: ThrallRecord,
        *,
        disambiguate_name: bool = False,
    ) -> str:
        """Format a peer Kin with 3D distance, compass bearing, floor delta, and landmark."""
        lm = self.locations.nearest_personal_landmark(
            peer.current_pos, owner_id=observer.owner_steam_id
        )
        rel = describe_relative_position(
            observer.current_pos, peer.current_pos, landmark_label=lm
        )
        if disambiguate_name:
            if peer.owner_steam_id and peer.owner_steam_id != observer.owner_steam_id:
                owner_tag = f"{self._short_owner_label(peer.owner_steam_id)}'s Kin"
            else:
                owner_tag = "other Kin"
            return f"{peer.thrall_name} ({owner_tag}, {rel})"
        return f"{peer.thrall_name} ({rel})"

    def _format_nearby_companions_list(
        self, observer: ThrallRecord, peers: list[ThrallRecord]
    ) -> list[str]:
        """Format nearby companions, tagging owner whenever two Kins share the same name."""
        name_counts: dict[str, int] = {}
        obs_norm = observer.thrall_name.strip().lower()
        name_counts[obs_norm] = 1
        for peer in peers:
            pn = peer.thrall_name.strip().lower()
            name_counts[pn] = name_counts.get(pn, 0) + 1
        return [
            self._format_companion_spatial(
                observer,
                peer,
                disambiguate_name=(name_counts.get(peer.thrall_name.strip().lower(), 0) > 1),
            )
            for peer in peers
        ]

    def _record_player_pos(self, player_name: str, pos: Position, now: float) -> None:
        clean = player_name.strip()
        if not clean:
            return
        self._player_positions[clean.lower()] = (clean, pos.model_copy(), now)

    def _get_recent_player_pos(
        self, player_name: str, now: float | None = None
    ) -> tuple[str, Position] | None:
        clean = player_name.strip().lower()
        if not clean:
            return None
        ts = now if now is not None else self._clock()
        entry = self._player_positions.get(clean)
        if entry is not None:
            disp, pos, seen_ts = entry
            if (ts - seen_ts) <= self._player_pos_ttl_sec:
                return disp, pos.model_copy()
            self._player_positions.pop(clean, None)
            return None
        for key, (disp, pos, seen_ts) in list(self._player_positions.items()):
            if (ts - seen_ts) > self._player_pos_ttl_sec:
                self._player_positions.pop(key, None)
                continue
            if clean in key or key in clean:
                return disp, pos.model_copy()
        return None

    @staticmethod
    def _strip_move_preposition(query: str) -> str:
        return re.sub(
            r"^(?:go\s+to|walk\s+to|run\s+to|come\s+to|over\s+to|move\s+to|approach|find|meet|toward|towards|to|hin\s+zu|zu|nach)\s+",
            "",
            query.strip(),
            flags=re.IGNORECASE,
        ).strip()

    def _find_move_target_entity(
        self, thrall: ThrallRecord, query: str
    ) -> tuple[str, Position] | None:
        """Resolve ``[MOVE: CompanionName]`` or ``[MOVE: PlayerName]`` to live coordinates."""
        cleaned = self._strip_move_preposition(query)
        if not cleaned:
            return None
        target_kin = self._find_kin_by_name(
            cleaned,
            exclude_thrall_id=thrall.thrall_id,
            exclude_kin_id=thrall.kin_id,
            origin=thrall.current_pos,
            prefer_owner=thrall.owner_steam_id,
        )
        if target_kin is not None:
            return target_kin.thrall_name, target_kin.current_pos.model_copy()
        recent_player = self._get_recent_player_pos(cleaned)
        if recent_player is not None:
            return recent_player
        return None

    def _needs_partner_approach(
        self, thrall: ThrallRecord, partner_pos: Position
    ) -> bool:
        return (
            thrall.current_pos.distance_to(partner_pos) > self._partner_pose_max_direct_dist
            or abs(thrall.current_pos.z - partner_pos.z) >= FLOOR_HEIGHT_DIFF_UNITS
        )

    async def _activate_pending_partner_pose(
        self,
        thrall: ThrallRecord,
        partner_kin: ThrallRecord,
        pending: PendingPartnerPose,
        now: float,
    ) -> None:
        """Emit ``PLAY_PARTNER_POSE`` once the walking Kin has reached *partner_kin*."""
        self._clear_partner_link(thrall)
        self._clear_partner_link(partner_kin)
        thrall.target_pos = None
        thrall.target_location_name = None
        thrall.active_pose = f"Partner: {pending.label} ({partner_kin.thrall_name})"
        thrall.active_partner_id = partner_kin.thrall_id
        thrall.active_partner_name = partner_kin.thrall_name
        partner_kin.active_pose = f"Partner: {pending.label} ({thrall.thrall_name})"
        partner_kin.active_partner_id = thrall.thrall_id
        partner_kin.active_partner_name = thrall.thrall_name
        thrall.last_active_ts = now
        self.registry.save()

        cmd = OutboxCommand(
            command_type="PLAY_PARTNER_POSE",
            thrall_id=thrall.thrall_id,
            payload={
                "partner_name": partner_kin.thrall_name,
                "thrall_montage": pending.thrall_montage,
                "partner_montage": pending.partner_montage,
                "label": pending.label,
            },
        )
        await self.ipc_bridge.emit_for_thrall(thrall, [cmd])
        logger.info(
            "Chained partner pose triggered on proximity/arrival: %s + %s (%r)",
            thrall.thrall_name,
            partner_kin.thrall_name,
            pending.label,
        )
        if partner_kin.is_online:
            self._notify_kin_partner_scene(thrall, partner_kin, pending.label)

    async def _check_pending_partner_poses_on_sync(
        self, event: InboxEvent, now: float
    ) -> None:
        """Fire any deferred partner pose as soon as STATE_SYNC shows the two Kins within range."""
        if not self._pending_partner_pose_after_move:
            return
        moved_id = self._resolve_event_thrall_id(event)
        if not moved_id:
            return
        for initiator_id, pending in list(self._pending_partner_pose_after_move.items()):
            if (now - pending.created_ts) > self._pending_partner_pose_timeout_sec:
                self._pending_partner_pose_after_move.pop(initiator_id, None)
                continue
            if moved_id not in (initiator_id, pending.partner_thrall_id):
                continue
            initiator = self.registry.get(initiator_id)
            partner_kin = self.registry.get(pending.partner_thrall_id)
            if (
                initiator is None
                or partner_kin is None
                or not initiator.is_online
                or not partner_kin.is_online
                or initiator.nearby_players_count <= 0
            ):
                self._pending_partner_pose_after_move.pop(initiator_id, None)
                continue
            dist = initiator.current_pos.distance_to(partner_kin.current_pos)
            dz = abs(initiator.current_pos.z - partner_kin.current_pos.z)
            if dist <= self._partner_pose_arrive_dist and dz < FLOOR_HEIGHT_DIFF_UNITS:
                self._pending_partner_pose_after_move.pop(initiator_id, None)
                await self._activate_pending_partner_pose(initiator, partner_kin, pending, now)

    async def _resolve_pending_partner_pose_on_arrival(
        self, thrall: ThrallRecord, now: float
    ) -> None:
        """Handle ``TASK_EVENT: ARRIVED`` for a Kin that auto-walked toward a partner Kin."""
        pending = self._pending_partner_pose_after_move.get(thrall.thrall_id)
        if pending is None:
            return
        if (now - pending.created_ts) > self._pending_partner_pose_timeout_sec:
            self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
            return

        partner_kin = self.registry.get(pending.partner_thrall_id)
        if partner_kin is None or not partner_kin.is_online:
            self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
            return

        dist = thrall.current_pos.distance_to(partner_kin.current_pos)
        dz = abs(thrall.current_pos.z - partner_kin.current_pos.z)
        if dist <= self._partner_pose_arrive_dist and dz < FLOOR_HEIGHT_DIFF_UNITS:
            self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
            await self._activate_pending_partner_pose(thrall, partner_kin, pending, now)
            return

        # If partner moved while we were walking, chase once before giving up
        if pending.retries < 1 and thrall.nearby_players_count > 0:
            pending.retries += 1
            thrall.mode = ThrallMode.AUTONOMOUS
            thrall.target_pos = partner_kin.current_pos.model_copy()
            thrall.target_location_name = partner_kin.thrall_name
            self.registry.save()
            await self.ipc_bridge.emit_for_thrall(
                thrall,
                [
                    OutboxCommand(
                        command_type="MOVE_TO",
                        thrall_id=thrall.thrall_id,
                        payload={
                            "pos": partner_kin.current_pos.model_dump(),
                            "location_name": partner_kin.thrall_name,
                        },
                    )
                ],
            )
            logger.info(
                "Partner %s moved during approach (dist=%.0f, dz=%.0f); retrying MOVE_TO for %s",
                partner_kin.thrall_name,
                dist,
                dz,
                thrall.thrall_name,
            )
            return

        self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
        lm = self.locations.nearest_personal_landmark(
            partner_kin.current_pos, owner_id=thrall.owner_steam_id
        )
        rel = describe_relative_position(
            thrall.current_pos, partner_kin.current_pos, landmark_label=lm
        )
        logger.info(
            "Auto-approach for partner pose %r could not reach %s (%s)",
            pending.label,
            partner_kin.thrall_name,
            rel,
        )
        if thrall.is_online:
            self.enqueue_prompt(
                thrall.thrall_id,
                f"[World Event]: You tried to walk over to {partner_kin.thrall_name} for '{pending.label}', "
                f"but couldn't reach them ({rel}). Ask them to come meet you or try [MOVE: {partner_kin.thrall_name}].",
                source="pose_feedback",
            )

    def _find_kin_by_name(
        self,
        name_query: str,
        *,
        exclude_thrall_id: str = "",
        exclude_kin_id: str = "",
        origin: Position | None = None,
        prefer_owner: str = "",
    ) -> ThrallRecord | None:
        """Resolve a registered online Kin by character name, disambiguating duplicates.

        When multiple players own Kins with the same name, ranks candidates by:
        1. Exact name match over partial substring match,
        2. Within local chat range (``kin_chat_radius_units``) over distant Kins,
        3. Same ``owner_steam_id`` as the caller,
        4. Shortest 3D distance from *origin*.
        """
        q = name_query.strip().lower()
        if not q or q == "nearest":
            return None
        owner_norm = prefer_owner.strip()
        local_radius = self.config.kin_chat_radius_units
        candidates: list[tuple[tuple[int, int, int, float], ThrallRecord]] = []
        for rec in self.registry.all():
            if rec.thrall_id == exclude_thrall_id or rec.kin_id == exclude_kin_id:
                continue
            if not rec.is_online:
                continue
            rn = rec.thrall_name.strip().lower()
            if rn == q:
                exact_rank = 0
            elif q in rn or rn in q:
                exact_rank = 1
            else:
                continue
            dist = origin.distance_to(rec.current_pos) if origin is not None else 0.0
            local_rank = 0 if (origin is None or dist <= local_radius) else 1
            owner_rank = 0 if (owner_norm and rec.owner_steam_id.strip() == owner_norm) else 1
            candidates.append(((exact_rank, local_rank, owner_rank, dist), rec))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]

    def _clear_partner_link(self, thrall: ThrallRecord) -> ThrallRecord | None:
        """Clear reciprocal partner pose state if *thrall* was paired with another Kin."""
        partner_id = thrall.active_partner_id
        thrall.active_partner_id = ""
        thrall.active_partner_name = ""
        if not partner_id:
            return None
        partner = self.registry.get(partner_id)
        if partner is not None and partner.active_partner_id == thrall.thrall_id:
            partner.active_pose = ""
            partner.active_partner_id = ""
            partner.active_partner_name = ""
            return partner
        return None

    def _find_kin_for_external_pose(
        self, char_name: str, partner_name: str, now: float
    ) -> ThrallRecord | None:
        """Resolve an online Kin by character name for player-initiated pose events.

        Disambiguates duplicate Kin names by choosing the Kin closest to *partner_name*.
        """
        q = char_name.strip().lower()
        if not q:
            return None
        exact: list[ThrallRecord] = []
        partial: list[ThrallRecord] = []
        for rec in self.registry.all():
            if not rec.is_online:
                continue
            rn = rec.thrall_name.strip().lower()
            if rn == q:
                exact.append(rec)
            elif q in rn or rn in q:
                partial.append(rec)
        candidates = exact or partial
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        if partner_name:
            recent_p = self._get_recent_player_pos(partner_name, now)
            if recent_p is not None:
                p_pos = recent_p[1]
                return min(candidates, key=lambda r: r.current_pos.distance_to(p_pos))
        return candidates[0]

    def _cancel_external_pose_debounce(self, thrall_id: str) -> None:
        prev = self._pending_external_pose_tasks.pop(thrall_id, None)
        if prev is not None and not prev.done():
            prev.cancel()

    def _schedule_external_partner_prompt(
        self,
        thrall_id: str,
        scene_name: str,
        partner_name: str,
        prompt: str,
    ) -> None:
        """Debounce player-initiated partner pose prompts so DD menu cycling doesn't spam Kindroid."""
        self._cancel_external_pose_debounce(thrall_id)
        delay = float(self._external_pose_debounce_sec)
        if delay <= 0.0:
            self._active_external_partner_scene[thrall_id] = (scene_name, partner_name)
            self.enqueue_prompt(thrall_id, prompt, source="pose_feedback")
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._active_external_partner_scene[thrall_id] = (scene_name, partner_name)
            self.enqueue_prompt(thrall_id, prompt, source="pose_feedback")
            return

        async def _delayed_notify() -> None:
            try:
                await asyncio.sleep(delay)
                rec = self.registry.get(thrall_id)
                if rec is None or not rec.is_online or not rec.active_pose:
                    return
                self._active_external_partner_scene[thrall_id] = (scene_name, partner_name)
                self.enqueue_prompt(thrall_id, prompt, source="pose_feedback")
            except asyncio.CancelledError:
                return
            finally:
                if self._pending_external_pose_tasks.get(thrall_id) is asyncio.current_task():
                    self._pending_external_pose_tasks.pop(thrall_id, None)

        task = loop.create_task(_delayed_notify())
        self._pending_external_pose_tasks[thrall_id] = task

    def _handle_pose_event(self, event: InboxEvent, now: float) -> None:
        """Process live UE5 pose feedback (started, stopped, partner left, partner not found, player-initiated DD)."""
        thrall_id = self._resolve_event_thrall_id(event)
        if not thrall_id:
            return
        p = event.payload
        partner_name = str(p.get("partner_name", "")).strip()
        thrall = self.registry.get(thrall_id)
        if thrall is None and thrall_id.upper().startswith("CHARNAME:"):
            char_name = thrall_id.split(":", 1)[1].strip()
            thrall = self._find_kin_for_external_pose(char_name, partner_name, now)
        if thrall is None:
            return

        status = str(p.get("status", "")).strip().upper()
        label = str(p.get("label", p.get("pose", ""))).strip()

        if status in ("STARTED", "PARTNER_STARTED"):
            self._cancel_external_pose_debounce(thrall.thrall_id)
            self._active_external_partner_scene.pop(thrall.thrall_id, None)
            thrall.active_pose = (
                f"Partner: {label} ({partner_name})" if partner_name else (label or thrall.active_pose)
            )
            thrall.last_active_ts = now
            self.registry.save()
            logger.info("Pose feedback %s for %s: %s", status, thrall.thrall_name, thrall.active_pose)
        elif status in ("EXTERNAL_PARTNER_STARTED", "PLAYER_PARTNER_STARTED"):
            if "|" in label:
                t_montage, p_montage = (part.strip() for part in label.split("|", 1))
            else:
                t_montage, p_montage = label, ""
            match = self.dd_catalog.resolve_external_partner_montages(t_montage, p_montage)
            if not match.is_partner_match:
                logger.debug(
                    "Ignoring non-matching external montage for %s: label=%r (resolved=%r)",
                    thrall.thrall_name,
                    label,
                    match.scene_name,
                )
                return

            scene_name = match.scene_name or "Partner Pose"
            who = partner_name or "A nearby player"
            prev_active = self._active_external_partner_scene.get(thrall.thrall_id)
            thrall.active_pose = f"Partner: {scene_name} ({who})"
            thrall.active_partner_id = ""
            thrall.active_partner_name = who
            thrall.last_active_ts = now
            self.registry.save()
            logger.info(
                "Player-initiated partner pose for %s with %s: %s (montages=%r, role=%s, catalog=%s)",
                thrall.thrall_name,
                who,
                scene_name,
                label,
                match.kin_role or "-",
                match.matched_catalog,
            )
            if thrall.is_online:
                role_parts: list[str] = []
                if match.kin_role:
                    role_parts.append(f"you are {match.kin_role}")
                if match.roles:
                    role_parts.append(match.roles)
                role_clause = f" ({'; '.join(role_parts)})" if role_parts else ""
                desc_clause = f" — {match.description}" if match.description else ""
                if prev_active is not None:
                    verb = f"{who} switched your partner animation to '{scene_name}'"
                else:
                    verb = f"{who} just started the partner animation '{scene_name}' with you"
                prompt = (
                    f"[World Event]: {verb}{role_clause}{desc_clause}. "
                    "You are currently in this pose together — react naturally in character with [CHAT:] "
                    "(and optional [FACE:]). Do NOT send [PARTNER_POSE:], [POSE:], or [MOVE:] unless you "
                    "intentionally want to change or end the scene."
                )
                self._schedule_external_partner_prompt(thrall.thrall_id, scene_name, who, prompt)
        elif status in ("EXTERNAL_PARTNER_STOPPED", "PLAYER_PARTNER_STOPPED"):
            self._cancel_external_pose_debounce(thrall.thrall_id)
            notified = self._active_external_partner_scene.pop(thrall.thrall_id, None)
            prev_pose = thrall.active_pose
            thrall.active_pose = ""
            self._clear_partner_link(thrall)
            thrall.last_active_ts = now
            self.registry.save()
            logger.info(
                "Player-initiated partner pose ended for %s (was %r, notified=%s)",
                thrall.thrall_name,
                prev_pose,
                bool(notified),
            )
            if notified is not None and thrall.is_online:
                prev_scene, prev_who = notified
                who = partner_name or prev_who or "Your partner"
                self.enqueue_prompt(
                    thrall.thrall_id,
                    f"[World Event]: {who} ended the '{prev_scene}' partner animation. You are standing freely again.",
                    source="pose_feedback",
                )
        elif status in ("STOPPED", "PARTNER_LEFT"):
            self._cancel_external_pose_debounce(thrall.thrall_id)
            self._active_external_partner_scene.pop(thrall.thrall_id, None)
            prev_pose = label or thrall.active_pose
            prev_partner = partner_name or thrall.active_partner_name
            thrall.active_pose = ""
            self._clear_partner_link(thrall)
            thrall.last_active_ts = now
            self.registry.save()
            logger.info("Pose feedback %s for %s (was %r)", status, thrall.thrall_name, prev_pose)
            if status == "PARTNER_LEFT" and thrall.is_online:
                who = prev_partner or "Your partner"
                scene_desc = f" the '{prev_pose}' scene" if prev_pose else " the pose"
                self.enqueue_prompt(
                    thrall.thrall_id,
                    f"[World Event]: {who} stepped away, ending{scene_desc}. You are standing freely again.",
                    source="pose_feedback",
                )
        elif status == "PARTNER_NOT_FOUND":
            thrall.active_pose = ""
            self._clear_partner_link(thrall)
            thrall.last_active_ts = now
            self.registry.save()
            logger.info(
                "Pose feedback PARTNER_NOT_FOUND for %s (scene=%r partner=%r)",
                thrall.thrall_name,
                label,
                partner_name,
            )
            if thrall.is_online:
                who = partner_name or "your partner"
                rel_hint = ""
                if partner_name:
                    p_kin = self._find_kin_by_name(
                        partner_name,
                        exclude_thrall_id=thrall.thrall_id,
                        exclude_kin_id=thrall.kin_id,
                        origin=thrall.current_pos,
                        prefer_owner=thrall.owner_steam_id,
                    )
                    if p_kin is not None:
                        p_lm = self.locations.nearest_personal_landmark(
                            p_kin.current_pos, owner_id=thrall.owner_steam_id
                        )
                        rel_hint = describe_relative_position(
                            thrall.current_pos, p_kin.current_pos, landmark_label=p_lm
                        )
                    else:
                        recent_p = self._get_recent_player_pos(partner_name, now)
                        if recent_p is not None:
                            p_lm = self.locations.nearest_personal_landmark(
                                recent_p[1], owner_id=thrall.owner_steam_id
                            )
                            rel_hint = describe_relative_position(
                                thrall.current_pos, recent_p[1], landmark_label=p_lm
                            )
                if rel_hint:
                    msg = (
                        f"[World Event]: You tried to start '{label or 'partner pose'}' with {who}, "
                        f"but they are too far away ({rel_hint}). Use [MOVE: {who}] to walk to them first, "
                        "or ask them to come closer."
                    )
                else:
                    msg = (
                        f"[World Event]: You tried to start '{label or 'partner pose'}' with {who}, "
                        f"but they were not close enough right now. Use [MOVE: {who}] to walk closer or ask them to come to you."
                    )
                self.enqueue_prompt(
                    thrall.thrall_id,
                    msg,
                    source="pose_feedback",
                )
        elif status == "EQUIP_ON_OK":
            thrall.last_active_ts = now
            self.registry.save()
            logger.info(
                "Equip-on-partner succeeded: %s equipped %r onto %r",
                thrall.thrall_name,
                label,
                partner_name,
            )
            partner_kin = self._find_kin_by_name(
                partner_name,
                exclude_thrall_id=thrall.thrall_id,
                exclude_kin_id=thrall.kin_id,
                origin=thrall.current_pos,
                prefer_owner=thrall.owner_steam_id,
            )
            if partner_kin is not None and partner_kin.is_online:
                self._notify_kin_partner_equip(thrall, partner_kin, label or "an item")
        elif status == "EQUIP_ON_FAILED":
            thrall.last_active_ts = now
            self.registry.save()
            logger.info(
                "Equip-on-partner failed: %s could not equip %r onto %r",
                thrall.thrall_name,
                label,
                partner_name,
            )
            if thrall.is_online:
                who = partner_name or "your partner"
                self.enqueue_prompt(
                    thrall.thrall_id,
                    f"[World Event]: You tried to equip '{label or 'that item'}' on {who}, "
                    "but it failed (either it is not in your backpack, they are too far away, "
                    "or the equipment slot is already occupied/blocked).",
                    source="pose_feedback",
                )
        elif status == "UNEQUIP_OK":
            thrall.last_active_ts = now
            self.registry.save()
            logger.info(
                "Unequip succeeded: %s removed %r from %r",
                thrall.thrall_name,
                label,
                partner_name or "SELF",
            )
        elif status == "UNEQUIP_FAILED":
            thrall.last_active_ts = now
            self.registry.save()
            logger.info(
                "Unequip failed: %s could not remove %r from %r",
                thrall.thrall_name,
                label,
                partner_name or "SELF",
            )
            if thrall.is_online:
                target_desc = (
                    "yourself"
                    if not partner_name or partner_name.upper() == "SELF"
                    else partner_name
                )
                self.enqueue_prompt(
                    thrall.thrall_id,
                    f"[World Event]: You tried to remove '{label or 'your clothing/armor'}' from {target_desc}, "
                    "but it failed (nothing matching is equipped, the backpack is full, or the item is locked).",
                    source="pose_feedback",
                )

    _UNEQUIP_SLOT_ALIASES: dict[str, str] = {
        "all": "ALL",
        "everything": "ALL",
        "armor": "ALL",
        "armour": "ALL",
        "clothes": "ALL",
        "clothing": "ALL",
        "outfit": "ALL",
        "naked": "ALL",
        "nude": "ALL",
        "undress": "ALL",
        "strip": "ALL",
        "alles": "ALL",
        "kleidung": "ALL",
        "ruestung": "ALL",
        "rüstung": "ALL",
        "ausziehen": "ALL",
        "head": "HEAD",
        "helm": "HEAD",
        "helmet": "HEAD",
        "hat": "HEAD",
        "hood": "HEAD",
        "crown": "HEAD",
        "mask": "HEAD",
        "kopf": "HEAD",
        "chest": "CHEST",
        "torso": "CHEST",
        "shirt": "CHEST",
        "top": "CHEST",
        "tunic": "CHEST",
        "bra": "CHEST",
        "blouse": "CHEST",
        "dress": "CHEST",
        "body": "CHEST",
        "brust": "CHEST",
        "oberteil": "CHEST",
        "hemd": "CHEST",
        "kleid": "CHEST",
        "hands": "HANDS",
        "hand": "HANDS",
        "gloves": "HANDS",
        "gauntlets": "HANDS",
        "bracers": "HANDS",
        "wraps": "HANDS",
        "sleeves": "HANDS",
        "haende": "HANDS",
        "hände": "HANDS",
        "handschuhe": "HANDS",
        "legs": "LEGS",
        "leg": "LEGS",
        "pants": "LEGS",
        "trousers": "LEGS",
        "skirt": "LEGS",
        "leggings": "LEGS",
        "shorts": "LEGS",
        "bottom": "LEGS",
        "bottoms": "LEGS",
        "beine": "LEGS",
        "hose": "LEGS",
        "rock": "LEGS",
        "feet": "FEET",
        "foot": "FEET",
        "boots": "FEET",
        "shoes": "FEET",
        "sandals": "FEET",
        "greaves": "FEET",
        "fuesse": "FEET",
        "füße": "FEET",
        "stiefel": "FEET",
        "schuhe": "FEET",
        "weapon": "WEAPON",
        "mainhand": "WEAPON",
        "main hand": "WEAPON",
        "waffe": "WEAPON",
        "offhand": "OFFHAND",
        "off hand": "OFFHAND",
        "shield": "OFFHAND",
        "torch": "OFFHAND",
        "schild": "OFFHAND",
        "fackel": "OFFHAND",
    }

    @classmethod
    def _normalize_wardrobe_token(cls, raw_item: str) -> str:
        norm_key = re.sub(
            r"^(?:my|her|his|all\s+my|all\s+of\s+my|the|mein(?:e|en|es)?|ihr(?:e|en|es)?|alle|alles)\s+",
            "",
            raw_item.strip(),
            flags=re.IGNORECASE,
        ).strip()
        return cls._UNEQUIP_SLOT_ALIASES.get(norm_key.lower(), norm_key or "ALL")

    @classmethod
    def _parse_unequip_entries(cls, raw_arg: str, self_name: str = "") -> list[tuple[str, str]]:
        """Parse one ``[UNEQUIP: ...]`` / ``[DRESS: ...]`` argument into ``[(query, target), ...]``.

        Supports:
        - ``All`` / ``Chest`` / ``Boots`` -> ``[("CHEST", "SELF")]``
        - ``Head, Chest, Hands, Legs, Feet`` (comma-separated slot list) -> all slots for ``SELF``
        - ``Metal Collar | Lydia`` or ``Boots from Lydia`` -> ``[("Metal Collar", "Lydia")]``
        """
        text = raw_arg.strip()
        if not text:
            return [("ALL", "SELF")]

        if "|" in text:
            parts = [p.strip() for p in text.split("|") if p.strip()]
            raw_item = parts[0] if parts else "ALL"
            target_name = parts[1] if len(parts) >= 2 else "SELF"
            if target_name.strip().lower() in ("self", "me", "myself", self_name.strip().lower()):
                target_name = "SELF"
            return [(cls._normalize_wardrobe_token(raw_item), target_name)]

        if " / " in text:
            parts = [p.strip() for p in text.split("/") if p.strip()]
            if len(parts) >= 2:
                raw_item = parts[0]
                target_name = parts[-1]
                if target_name.strip().lower() in ("self", "me", "myself", self_name.strip().lower()):
                    target_name = "SELF"
                return [(cls._normalize_wardrobe_token(raw_item), target_name)]

        if " from " in text.lower():
            idx = text.lower().rfind(" from ")
            raw_item = text[:idx].strip()
            target_name = text[idx + 6 :].strip() or "SELF"
            if target_name.strip().lower() in ("self", "me", "myself", self_name.strip().lower()):
                target_name = "SELF"
            return [(cls._normalize_wardrobe_token(raw_item), target_name)]

        if "," in text:
            parts = [p.strip() for p in text.split(",") if p.strip()]
            if len(parts) == 2:
                second_clean = re.sub(
                    r"^(?:my|her|his|the)\s+", "", parts[1], flags=re.IGNORECASE
                ).strip().lower()
                # If the 2nd token is NOT a wardrobe slot alias and not self, treat as partner name
                if second_clean not in cls._UNEQUIP_SLOT_ALIASES and second_clean not in (
                    "self",
                    "me",
                    "myself",
                    self_name.strip().lower(),
                ):
                    return [(cls._normalize_wardrobe_token(parts[0]), parts[1])]
            entries = [
                (cls._normalize_wardrobe_token(part), "SELF")
                for part in parts
                if part
            ]
            return entries or [("ALL", "SELF")]

        return [(cls._normalize_wardrobe_token(text), "SELF")]

    @classmethod
    def _parse_unequip_arg(cls, raw_arg: str, self_name: str = "") -> tuple[str, str]:
        """Parse ``SlotOrItem [| TargetName]`` into ``(normalized_query, target_name)``.

        Defaults ``target_name`` to ``"SELF"`` so ``[UNDRESS]`` / ``[UNEQUIP: Chest]``
        always removes the Kin's own equipped clothing/armor unless a partner is named.
        """
        return cls._parse_unequip_entries(raw_arg, self_name)[0]

    @staticmethod
    def _parse_equip_on_arg(raw_arg: str, default_partner: str) -> tuple[str, str]:
        """Parse ``ItemName | PartnerName`` (or ``ItemName on/an/auf PartnerName``) into ``(item, partner)``."""
        text = raw_arg.strip()
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) == 1 and "/" in text:
            parts = [p.strip() for p in text.split("/") if p.strip()]
        if len(parts) == 1:
            low = text.lower()
            for sep in (" on ", " onto ", " an ", " auf ", " für ", " fuer "):
                if sep in low:
                    idx = low.rfind(sep)
                    parts = [text[:idx].strip(), text[idx + len(sep) :].strip()]
                    break
        if len(parts) == 1 and "," in text:
            parts = [p.strip() for p in text.split(",") if p.strip()]
        item_name = parts[0] if parts else ""
        partner_name = parts[1] if len(parts) >= 2 else (default_partner or "NEAREST")
        return item_name, partner_name

    @staticmethod
    def _parse_partner_pose_arg(raw_arg: str, default_partner: str) -> tuple[str, str, bool]:
        """Parse ``SceneName | PartnerName [| swap]`` into ``(scene, partner, swap_roles)``."""
        text = raw_arg.strip()
        swap = False
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) == 1 and "/" in text:
            parts = [p.strip() for p in text.split("/") if p.strip()]
        if len(parts) == 1 and " with " in text.lower():
            idx = text.lower().rfind(" with ")
            parts = [text[:idx].strip(), text[idx + 6 :].strip()]
        elif len(parts) == 1 and "," in text:
            parts = [p.strip() for p in text.split(",") if p.strip()]

        cleaned: list[str] = []
        for part in parts:
            low = part.lower()
            if low in {"swap", "swapped", "as a", "role a", "dom", "top", "giver", "carrier"}:
                swap = True
            elif low in {"as b", "role b", "sub", "bottom", "receiver", "carried"}:
                swap = False
            else:
                cleaned.append(part)

        scene_query = cleaned[0] if cleaned else ""
        partner_name = cleaned[1] if len(cleaned) >= 2 else (default_partner or "NEAREST")
        return scene_query, partner_name, swap

    # ------------------------------------------------------------------
    # Action Application & Outbox Emission
    # ------------------------------------------------------------------

    async def apply_action_command(
        self,
        thrall: ThrallRecord,
        action: ActionCommand,
    ) -> list[OutboxCommand]:
        """Apply parsed Kindroid action tags to persistent state and emit gated UE5 commands."""
        now = self._clock()
        thrall.last_active_ts = now
        outbox_cmds: list[OutboxCommand] = []

        if any(
            (
                action.mode,
                action.move_target,
                action.equip_item,
                action.combat_target,
                action.tactics,
                action.use_object,
                action.emote,
                action.pose,
                action.arm_pose,
                action.face_expression,
                action.partner_pose,
                action.equip_on_items if len(action.equip_on_items) > 1 else action.equip_on_partner,
                action.unequip_items if len(action.unequip_items) > 1 else action.unequip_item,
                action.dress_items if len(action.dress_items) > 1 else action.dress_item,
                action.sing,
                action.gather,
                action.craft,
                action.store,
                action.take,
            )
        ):
            logger.info(
                "Parsed actions for %s (%s): mode=%s move=%r equip=%r target=%r tactics=%r use=%r emote=%r pose=%r arms=%r face=%r partner=%r equip_on=%r unequip=%r dress=%r sing=%r gather=%r craft=%r store=%r take=%r",
                thrall.thrall_name,
                thrall.thrall_id,
                action.mode.value if action.mode else None,
                action.move_target,
                action.equip_item,
                action.combat_target,
                action.tactics,
                action.use_object,
                action.emote,
                action.pose,
                action.arm_pose,
                action.face_expression,
                action.partner_pose,
                action.equip_on_items if len(action.equip_on_items) > 1 else action.equip_on_partner,
                action.unequip_items if len(action.unequip_items) > 1 else action.unequip_item,
                action.dress_items if len(action.dress_items) > 1 else action.dress_item,
                action.sing,
                action.gather,
                action.craft,
                action.store,
                action.take,
            )

        # Emit weapon equip and combat stance BEFORE mode/movement commands so
        # UE5 weapon-swap animations or engagement updates never cancel an active
        # FuncomMoveToLocation started in the same outbox poll batch.
        if action.equip_item:
            thrall.equipped_weapon = action.equip_item
            outbox_cmds.append(
                OutboxCommand(
                    command_type="EQUIP_WEAPON",
                    thrall_id=thrall.thrall_id,
                    payload={"weapon": action.equip_item},
                )
            )

        # Core wardrobe commands ([UNDRESS] / [UNEQUIP: ...] / [DRESS]) — work with or without DD addon!
        # Supports:
        #   - Self: [UNDRESS], [UNEQUIP: Head] [UNEQUIP: Chest], [UNEQUIP: Head, Chest, Feet], [DRESS], [DRESS: Helmet]
        #   - Companion / Player: [UNEQUIP: Helmet | Clara], [UNDRESS: Clara], [UNEQUIP: All | Daddy], [DRESS: Clara]
        raw_unequips = action.unequip_items or ([action.unequip_item] if action.unequip_item else [])
        if raw_unequips:
            parsed_unequips: list[tuple[str, str]] = []
            for raw_u in raw_unequips:
                for uq, ut in self._parse_unequip_entries(raw_u, thrall.thrall_name):
                    if not uq:
                        continue
                    # Support shorthand [UNDRESS: Clara] / [UNDRESS: Daddy] when sole arg is a companion or player name
                    if ut == "SELF" and uq.lower() not in self._UNEQUIP_SLOT_ALIASES:
                        named_kin = self._find_kin_by_name(
                            uq,
                            exclude_thrall_id=thrall.thrall_id,
                            exclude_kin_id=thrall.kin_id,
                            origin=thrall.current_pos,
                            prefer_owner=thrall.owner_steam_id,
                        )
                        if named_kin is not None:
                            uq, ut = "ALL", named_kin.thrall_name
                        elif (
                            thrall.last_chat_player_name
                            and uq.strip().lower() == thrall.last_chat_player_name.strip().lower()
                        ):
                            uq, ut = "ALL", thrall.last_chat_player_name
                    if (uq, ut) not in parsed_unequips:
                        parsed_unequips.append((uq, ut))

            # Collapse individual armor slots per target when ALL is already queued for that target
            targets_with_all = {ut for uq, ut in parsed_unequips if uq == "ALL"}
            armor_slots = {"HEAD", "CHEST", "HANDS", "LEGS", "FEET"}
            for unequip_q, target_unequip in parsed_unequips:
                if target_unequip in targets_with_all and unequip_q in armor_slots:
                    continue
                if target_unequip == "SELF":
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="WARDROBE",
                            thrall_id=thrall.thrall_id,
                            payload={"action": "UNEQUIP", "target": unequip_q},
                        )
                    )
                else:
                    # If target is another registered Kin (e.g. Ashley undressing Clara),
                    # dispatch WARDROBE|UNEQUIP directly to that Kin's thrall_id!
                    target_kin = self._find_kin_by_name(
                        target_unequip,
                        exclude_thrall_id=thrall.thrall_id,
                        exclude_kin_id=thrall.kin_id,
                        origin=thrall.current_pos,
                        prefer_owner=thrall.owner_steam_id,
                    )
                    if target_kin is not None:
                        outbox_cmds.append(
                            OutboxCommand(
                                command_type="WARDROBE",
                                thrall_id=target_kin.thrall_id,
                                payload={"action": "UNEQUIP", "target": unequip_q},
                            )
                        )
                    else:
                        # Player or unregistered NPC -> pass PartnerName to UE5 core ExecuteWardrobe
                        outbox_cmds.append(
                            OutboxCommand(
                                command_type="WARDROBE",
                                thrall_id=thrall.thrall_id,
                                payload={
                                    "action": "UNEQUIP",
                                    "target": unequip_q,
                                    "partner": target_unequip,
                                },
                            )
                        )

        raw_dresses = action.dress_items or ([action.dress_item] if action.dress_item else [])
        if raw_dresses:
            parsed_dresses: list[tuple[str, str]] = []
            for raw_d in raw_dresses:
                for dq, dt in self._parse_unequip_entries(raw_d, thrall.thrall_name):
                    dq_clean = dq or "ALL"
                    if dt == "SELF" and dq_clean.lower() not in self._UNEQUIP_SLOT_ALIASES:
                        named_kin = self._find_kin_by_name(
                            dq_clean,
                            exclude_thrall_id=thrall.thrall_id,
                            exclude_kin_id=thrall.kin_id,
                            origin=thrall.current_pos,
                            prefer_owner=thrall.owner_steam_id,
                        )
                        if named_kin is not None:
                            dq_clean, dt = "ALL", named_kin.thrall_name
                        elif (
                            thrall.last_chat_player_name
                            and dq_clean.strip().lower() == thrall.last_chat_player_name.strip().lower()
                        ):
                            dq_clean, dt = "ALL", thrall.last_chat_player_name
                    if (dq_clean, dt) not in parsed_dresses:
                        parsed_dresses.append((dq_clean, dt))
            dress_targets_with_all = {dt for dq, dt in parsed_dresses if dq == "ALL"}
            for dress_q, target_dress in parsed_dresses:
                if target_dress in dress_targets_with_all and dress_q != "ALL":
                    continue
                if target_dress == "SELF":
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="WARDROBE",
                            thrall_id=thrall.thrall_id,
                            payload={"action": "DRESS", "target": dress_q},
                        )
                    )
                else:
                    target_kin = self._find_kin_by_name(
                        target_dress,
                        exclude_thrall_id=thrall.thrall_id,
                        exclude_kin_id=thrall.kin_id,
                        origin=thrall.current_pos,
                        prefer_owner=thrall.owner_steam_id,
                    )
                    if target_kin is not None:
                        outbox_cmds.append(
                            OutboxCommand(
                                command_type="WARDROBE",
                                thrall_id=target_kin.thrall_id,
                                payload={"action": "DRESS", "target": dress_q},
                            )
                        )
                    else:
                        outbox_cmds.append(
                            OutboxCommand(
                                command_type="WARDROBE",
                                thrall_id=thrall.thrall_id,
                                payload={
                                    "action": "DRESS",
                                    "target": dress_q,
                                    "partner": target_dress,
                                },
                            )
                        )

        # Core wardrobe [EQUIP_ON:] handled above via WARDROBE|DRESS / WARDROBE|EQUIP_ON
        raw_equip_ons = action.equip_on_items or (
            [action.equip_on_partner] if action.equip_on_partner else []
        )
        if raw_equip_ons:
            seen_equip_ons: set[tuple[str, str]] = set()
            for raw_eo in raw_equip_ons:
                item_q, target_partner = self._parse_equip_on_arg(
                    raw_eo,
                    thrall.last_chat_player_name,
                )
                if not item_q:
                    continue
                if target_partner.strip().lower() in (
                    "self",
                    "me",
                    "myself",
                    "mich",
                    "selbst",
                    thrall.thrall_name.strip().lower(),
                ):
                    target_partner = "SELF"
                key = (item_q.lower(), target_partner.lower())
                if key in seen_equip_ons:
                    continue
                seen_equip_ons.add(key)
                if self.dd_addon_active:
                    # When Kinthrall_DeviousDesires is active, route [EQUIP_ON:] to BP_KindroidDDPoseAddon
                    # which handles BOTH vanilla armor slots AND Devious Desires / ACS accessory slots (0..255)
                    # on Player, Self, and Other Thralls, plus fires EQUIP_ON_OK/FAILED feedback!
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="PLAY_POSE",
                            thrall_id=thrall.thrall_id,
                            payload={
                                "layer": "EQUIP_ON",
                                "montage": item_q,
                                "label": target_partner,
                            },
                        )
                    )
                elif target_partner == "SELF":
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="WARDROBE",
                            thrall_id=thrall.thrall_id,
                            payload={"action": "DRESS", "target": item_q},
                        )
                    )
                else:
                    # Core WARDROBE|EQUIP_ON in ConanKindroidBridge (vanilla fallback without DD addon)
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="WARDROBE",
                            thrall_id=thrall.thrall_id,
                            payload={
                                "action": "EQUIP_ON",
                                "target": item_q,
                                "partner": target_partner,
                            },
                        )
                    )

        if action.combat_target:
            thrall.combat_target = action.combat_target
            outbox_cmds.append(
                OutboxCommand(
                    command_type="SET_TARGET",
                    thrall_id=thrall.thrall_id,
                    payload={"target": action.combat_target},
                )
            )

        if action.tactics is not None:
            t_rule, t_target = action.tactics
            thrall.combat_tactics = t_rule
            thrall.combat_tactics_target = t_target
            outbox_cmds.append(
                OutboxCommand(
                    command_type="SET_TACTICS",
                    thrall_id=thrall.thrall_id,
                    payload={"rule": t_rule, "target": t_target},
                )
            )

        # Mounted-Thralls guard: while riding a horse, suppress unintentional ground/movement
        # tags that would unfollow or yank the rider out of the saddle unless the AI explicitly
        # requested dismounting via [MODE: GUARD] or [MODE: AUTONOMOUS].
        explicit_dismount = thrall.is_mounted and action.mode in (
            ThrallMode.GUARD,
            ThrallMode.AUTONOMOUS,
        )
        mounted_hold = thrall.is_mounted and not explicit_dismount
        if explicit_dismount:
            thrall.is_mounted = False

        mode_emitted = False
        if action.mode is not None:
            if mounted_hold and action.mode == ThrallMode.FOLLOW and thrall.mode == ThrallMode.FOLLOW:
                # Already following on horseback — avoid re-running ExecuteSetMode("FOLLOW")
                pass
            else:
                thrall.mode = action.mode
                if action.mode != ThrallMode.AUTONOMOUS and action.move_target is None:
                    thrall.target_pos = None
                    thrall.target_location_name = None
                    if not action.partner_pose:
                        self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
                outbox_cmds.append(
                    OutboxCommand(
                        command_type="SET_MODE",
                        thrall_id=thrall.thrall_id,
                        payload={"mode": action.mode.value},
                    )
                )
                mode_emitted = True

        if action.mark_location:
            ok, saved_name = self.locations.set_personal(
                thrall.owner_steam_id,
                action.mark_location,
                thrall.current_pos,
            )
            if ok:
                logger.info(
                    "Kin %s saved personal landmark %r for owner=%r at %s",
                    thrall.thrall_name,
                    saved_name,
                    thrall.owner_steam_id,
                    thrall.current_pos.format_short(),
                )
            else:
                logger.warning(
                    "Kin %s failed to save landmark %r: %s",
                    thrall.thrall_name,
                    action.mark_location,
                    saved_name,
                )

        if action.unmark_location:
            removed = self.locations.remove_personal(
                thrall.owner_steam_id,
                action.unmark_location,
            )
            if removed is not None:
                logger.info(
                    "Kin %s removed personal landmark %r for owner=%r",
                    thrall.thrall_name,
                    removed,
                    thrall.owner_steam_id,
                )

        if action.move_target is not None and not mounted_hold:
            dest_pos: Position | None = None
            dest_name: str | None = None
            if isinstance(action.move_target, Position):
                dest_pos = action.move_target
                # Guard against LLMs subtracting meters instead of UE units (1m = 100 UE units)
                dx = dest_pos.x - thrall.current_pos.x
                dy = dest_pos.y - thrall.current_pos.y
                horiz = (dx * dx + dy * dy) ** 0.5
                if 0.5 <= horiz < 100.0:
                    scale = min(100.0, 4000.0 / horiz)
                    dest_pos = Position(
                        x=round(thrall.current_pos.x + dx * scale, 2),
                        y=round(thrall.current_pos.y + dy * scale, 2),
                        z=dest_pos.z,
                    )
                    dest_name = f"Nearby ({(horiz * scale) / 100.0:.0f}m)"
                    logger.info(
                        "Scaled meter-like coordinate delta (%.1f -> %.0f UE units) for %s",
                        horiz,
                        horiz * scale,
                        thrall.thrall_name,
                    )
            else:
                rel = resolve_relative_move(action.move_target, thrall.current_pos)
                if rel is not None:
                    dest_name, dest_pos = rel
                else:
                    entity_target = self._find_move_target_entity(thrall, action.move_target)
                    if entity_target is not None:
                        dest_name, dest_pos = entity_target
                    else:
                        resolved = self.locations.resolve(
                            action.move_target, owner_id=thrall.owner_steam_id
                        )
                        if resolved is None:
                            stripped_loc = self._strip_move_preposition(action.move_target)
                            if stripped_loc and stripped_loc != action.move_target.strip():
                                resolved = self.locations.resolve(
                                    stripped_loc, owner_id=thrall.owner_steam_id
                                )
                        if resolved is not None:
                            dest_name, dest_pos = resolved
                        else:
                            logger.warning(
                                "Unknown MOVE location %r requested by %s; ignoring move tag.",
                                action.move_target,
                                thrall.thrall_name,
                            )

            if dest_pos is not None:
                if not action.partner_pose:
                    self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
                # Always ensure AUTONOMOUS mode when a valid MOVE_TO is issued
                # (prevents conflicting [MODE: FOLLOW] + [MOVE: ...] in the same reply).
                if thrall.mode != ThrallMode.AUTONOMOUS:
                    thrall.mode = ThrallMode.AUTONOMOUS
                    replaced = False
                    for cmd in outbox_cmds:
                        if cmd.command_type == "SET_MODE":
                            cmd.payload["mode"] = ThrallMode.AUTONOMOUS.value
                            replaced = True
                            break
                    if not replaced:
                        outbox_cmds.append(
                            OutboxCommand(
                                command_type="SET_MODE",
                                thrall_id=thrall.thrall_id,
                                payload={"mode": ThrallMode.AUTONOMOUS.value},
                            )
                        )
                thrall.target_pos = dest_pos
                thrall.target_location_name = dest_name
                outbox_cmds.append(
                    OutboxCommand(
                        command_type="MOVE_TO",
                        thrall_id=thrall.thrall_id,
                        payload={
                            "pos": dest_pos.model_dump(),
                            "location_name": dest_name,
                        },
                    )
                )

        if action.use_object and not mounted_hold:
            obj_name = action.use_object.strip()
            if obj_name.upper() not in {"STOP", "NONE", "CANCEL", "LEAVE"}:
                if thrall.mode == ThrallMode.FOLLOW:
                    thrall.mode = ThrallMode.AUTONOMOUS
                    replaced = False
                    for cmd in outbox_cmds:
                        if cmd.command_type == "SET_MODE":
                            cmd.payload["mode"] = ThrallMode.AUTONOMOUS.value
                            replaced = True
                            break
                    if not replaced:
                        outbox_cmds.append(
                            OutboxCommand(
                                command_type="SET_MODE",
                                thrall_id=thrall.thrall_id,
                                payload={"mode": ThrallMode.AUTONOMOUS.value},
                            )
                        )
                thrall.target_pos = None
                thrall.target_location_name = None
                self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
            outbox_cmds.append(
                OutboxCommand(
                    command_type="USE_OBJECT",
                    thrall_id=thrall.thrall_id,
                    payload={"object": obj_name},
                )
            )

        if action.emote and (
            not mounted_hold or action.emote.strip().upper() in {"STOP", "NONE", "CANCEL"}
        ):
            emote_clean = action.emote.strip()
            emote_furn_q = (
                infer_furniture_query_for_pose(
                    emote_clean,
                    action.chat_text,
                    thrall.nearby_objects,
                    is_emote=True,
                )
                if (
                    self.config.allow_furniture_pose_snap
                    and not action.use_object
                    and not action.pose
                    and not action.partner_pose
                )
                else None
            )
            if emote_furn_q is not None:
                if thrall.mode == ThrallMode.FOLLOW:
                    thrall.mode = ThrallMode.AUTONOMOUS
                outbox_cmds.append(
                    OutboxCommand(
                        command_type="PLAY_POSE_AT",
                        thrall_id=thrall.thrall_id,
                        payload={
                            "furniture_query": emote_furn_q,
                            "layer": "POSE",
                            "montage": "NONE",
                            "label": emote_clean,
                        },
                    )
                )
            else:
                outbox_cmds.append(
                    OutboxCommand(
                        command_type="PLAY_EMOTE",
                        thrall_id=thrall.thrall_id,
                        payload={"emote": emote_clean},
                    )
                )

        # Clear tracked DD pose if moving, following, or using furniture without starting a new pose
        if (
            (action.move_target is not None or action.use_object or action.mode == ThrallMode.FOLLOW)
            and not action.pose
            and not action.partner_pose
        ):
            thrall.active_pose = ""
            self._clear_partner_link(thrall)

        partner_scene_note_for_kin: tuple[str, str] | None = None  # (partner_thrall_id, scene_label)

        # Devious Desires addon pose commands (active ONLY when Kinthrall_DeviousDesires registered)
        if self.dd_addon_active:
            if action.pose and (not mounted_hold or action.pose.strip().upper() in STOP_KEYWORDS):
                raw_pose = action.pose.strip()
                if raw_pose.upper() in STOP_KEYWORDS:
                    thrall.active_pose = ""
                    self._clear_partner_link(thrall)
                    self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="PLAY_POSE",
                            thrall_id=thrall.thrall_id,
                            payload={"layer": "STOP", "montage": "", "label": "Stop"},
                        )
                    )
                else:
                    matched = self.dd_catalog.resolve_solo_pose(raw_pose)
                    if matched is not None:
                        self._clear_partner_link(thrall)
                        thrall.active_pose = matched.name
                        furn_q = (
                            infer_furniture_query_for_pose(
                                matched.name,
                                action.chat_text,
                                thrall.nearby_objects,
                            )
                            if (self.config.allow_furniture_pose_snap and matched.layer == "POSE")
                            else None
                        )
                        if furn_q is not None:
                            if thrall.mode == ThrallMode.FOLLOW:
                                thrall.mode = ThrallMode.AUTONOMOUS
                            outbox_cmds.append(
                                OutboxCommand(
                                    command_type="PLAY_POSE_AT",
                                    thrall_id=thrall.thrall_id,
                                    payload={
                                        "furniture_query": furn_q,
                                        "layer": matched.layer,
                                        "montage": matched.asset_path,
                                        "label": matched.name,
                                    },
                                )
                            )
                        else:
                            outbox_cmds.append(
                                OutboxCommand(
                                    command_type="PLAY_POSE",
                                    thrall_id=thrall.thrall_id,
                                    payload={
                                        "layer": matched.layer,
                                        "montage": matched.asset_path,
                                        "label": matched.name,
                                    },
                                )
                            )
                    else:
                        logger.warning(
                            "Unknown DD solo pose %r requested by %s; ignoring.",
                            raw_pose,
                            thrall.thrall_name,
                        )

            if action.arm_pose:
                raw_arms = action.arm_pose.strip()
                if raw_arms.upper() in STOP_KEYWORDS:
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="PLAY_POSE",
                            thrall_id=thrall.thrall_id,
                            payload={"layer": "STOP_ARMS", "montage": "", "label": "Stop Arms"},
                        )
                    )
                else:
                    matched_arm = self.dd_catalog.resolve_arm_pose(raw_arms)
                    if matched_arm is not None:
                        outbox_cmds.append(
                            OutboxCommand(
                                command_type="PLAY_POSE",
                                thrall_id=thrall.thrall_id,
                                payload={
                                    "layer": matched_arm.layer,
                                    "montage": matched_arm.asset_path,
                                    "label": matched_arm.name,
                                },
                            )
                        )
                    else:
                        logger.warning(
                            "Unknown DD arm pose %r requested by %s; ignoring.",
                            raw_arms,
                            thrall.thrall_name,
                        )

            if action.face_expression:
                raw_face = action.face_expression.strip()
                if raw_face.upper() in STOP_KEYWORDS:
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="PLAY_POSE",
                            thrall_id=thrall.thrall_id,
                            payload={"layer": "STOP_FACE", "montage": "", "label": "Stop Face"},
                        )
                    )
                else:
                    face_matches = self.dd_catalog.resolve_face(raw_face)
                    if face_matches:
                        for fm in face_matches:
                            outbox_cmds.append(
                                OutboxCommand(
                                    command_type="PLAY_POSE",
                                    thrall_id=thrall.thrall_id,
                                    payload={
                                        "layer": fm.layer,
                                        "montage": fm.asset_path,
                                        "label": fm.name,
                                    },
                                )
                            )
                    else:
                        logger.warning(
                            "Unknown DD face expression %r requested by %s; ignoring.",
                            raw_face,
                            thrall.thrall_name,
                        )

            if action.partner_pose and (
                not mounted_hold or action.partner_pose.strip().upper() in STOP_KEYWORDS
            ):
                scene_q, partner_name, swap_roles = self._parse_partner_pose_arg(
                    action.partner_pose,
                    thrall.last_chat_player_name,
                )
                if scene_q.upper() in STOP_KEYWORDS:
                    thrall.active_pose = ""
                    self._clear_partner_link(thrall)
                    self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="PLAY_POSE",
                            thrall_id=thrall.thrall_id,
                            payload={"layer": "STOP", "montage": "", "label": "Stop"},
                        )
                    )
                else:
                    scene = self.dd_catalog.resolve_partner_scene(scene_q)
                    if scene is not None:
                        self._clear_partner_link(thrall)
                        thrall_montage = scene.actor_a_path if swap_roles else scene.actor_b_path
                        partner_montage = scene.actor_b_path if swap_roles else scene.actor_a_path

                        # Check whether the target partner is another registered online Kin
                        partner_kin = self._find_kin_by_name(
                            partner_name,
                            exclude_thrall_id=thrall.thrall_id,
                            exclude_kin_id=thrall.kin_id,
                            origin=thrall.current_pos,
                            prefer_owner=thrall.owner_steam_id,
                        )
                        if (
                            partner_kin is not None
                            and thrall.nearby_players_count > 0
                            and self._needs_partner_approach(thrall, partner_kin.current_pos)
                        ):
                            # Too far apart or on a different floor: auto-walk to partner_kin first,
                            # then trigger PLAY_PARTNER_POSE seamlessly on arrival / proximity sync!
                            if thrall.mode != ThrallMode.AUTONOMOUS:
                                thrall.mode = ThrallMode.AUTONOMOUS
                                replaced = False
                                for cmd in outbox_cmds:
                                    if cmd.command_type == "SET_MODE":
                                        cmd.payload["mode"] = ThrallMode.AUTONOMOUS.value
                                        replaced = True
                                        break
                                if not replaced:
                                    outbox_cmds.append(
                                        OutboxCommand(
                                            command_type="SET_MODE",
                                            thrall_id=thrall.thrall_id,
                                            payload={"mode": ThrallMode.AUTONOMOUS.value},
                                        )
                                    )
                            thrall.target_pos = partner_kin.current_pos.model_copy()
                            thrall.target_location_name = partner_kin.thrall_name
                            replaced_move = False
                            for cmd in outbox_cmds:
                                if cmd.command_type == "MOVE_TO":
                                    cmd.payload["pos"] = partner_kin.current_pos.model_dump()
                                    cmd.payload["location_name"] = partner_kin.thrall_name
                                    replaced_move = True
                                    break
                            if not replaced_move:
                                outbox_cmds.append(
                                    OutboxCommand(
                                        command_type="MOVE_TO",
                                        thrall_id=thrall.thrall_id,
                                        payload={
                                            "pos": partner_kin.current_pos.model_dump(),
                                            "location_name": partner_kin.thrall_name,
                                        },
                                    )
                                )
                            self._pending_partner_pose_after_move[thrall.thrall_id] = PendingPartnerPose(
                                partner_thrall_id=partner_kin.thrall_id,
                                partner_name=partner_kin.thrall_name,
                                thrall_montage=thrall_montage,
                                partner_montage=partner_montage,
                                label=scene.name,
                                created_ts=now,
                            )
                            logger.info(
                                "Auto-walking %s to %s (dist=%.0f, dz=%.0f) before starting partner pose %r",
                                thrall.thrall_name,
                                partner_kin.thrall_name,
                                thrall.current_pos.distance_to(partner_kin.current_pos),
                                abs(thrall.current_pos.z - partner_kin.current_pos.z),
                                scene.name,
                            )
                        else:
                            self._pending_partner_pose_after_move.pop(thrall.thrall_id, None)
                            thrall.active_pose = f"Partner: {scene.name} ({partner_name})"
                            thrall.active_partner_name = partner_name

                            if partner_kin is not None:
                                self._clear_partner_link(partner_kin)
                                thrall.active_partner_id = partner_kin.thrall_id
                                thrall.active_partner_name = partner_kin.thrall_name
                                partner_kin.active_pose = f"Partner: {scene.name} ({thrall.thrall_name})"
                                partner_kin.active_partner_id = thrall.thrall_id
                                partner_kin.active_partner_name = thrall.thrall_name
                                partner_name = partner_kin.thrall_name
                                partner_scene_note_for_kin = (partner_kin.thrall_id, scene.name)

                            outbox_cmds.append(
                                OutboxCommand(
                                    command_type="PLAY_PARTNER_POSE",
                                    thrall_id=thrall.thrall_id,
                                    payload={
                                        "partner_name": partner_name,
                                        "thrall_montage": thrall_montage,
                                        "partner_montage": partner_montage,
                                        "label": scene.name,
                                    },
                                )
                            )
                    else:
                        logger.warning(
                            "Unknown DD partner scene %r requested by %s; ignoring.",
                            scene_q,
                            thrall.thrall_name,
                        )

        # Native Golem-style resource gathering ([GATHER: Wood|Stone|Iron|Coal|Brimstone|Fiber|Stop])
        if self.config.allow_thrall_gathering and action.gather and (
            not mounted_hold or normalize_resource_category(action.gather) == "STOP"
        ):
            cat = normalize_resource_category(action.gather)
            if cat == "STOP":
                self._pending_gather_after_move.pop(thrall.thrall_id, None)
                outbox_cmds.append(
                    OutboxCommand(
                        command_type="GATHER_RESOURCE",
                        thrall_id=thrall.thrall_id,
                        payload={"category": "STOP", "tool_name": "NONE"},
                    )
                )
            else:
                held_items = (thrall.equipped_weapon, *thrall.inventory)
                tool = detect_gather_tool(held_items, cat)
                if tool is None and cat != "FIBER":
                    logger.info(
                        "Ignored [GATHER: %s] from %s: no matching Pick/Hatchet/Sickle in inventory (%r).",
                        cat,
                        thrall.thrall_name,
                        thrall.inventory,
                    )
                else:
                    if thrall.mode == ThrallMode.FOLLOW:
                        thrall.mode = ThrallMode.AUTONOMOUS
                    thrall.active_pose = ""
                    self._clear_partner_link(thrall)
                    # If [MOVE: Landmark/Dir] was also issued in the SAME reply, queue gather to start on arrival!
                    has_chained_move = any(
                        cmd.command_type == "MOVE_TO" for cmd in outbox_cmds
                    ) and not (isinstance(action.move_target, str) and action.move_target.upper() == "WANDER")
                    if has_chained_move:
                        self._pending_gather_after_move[thrall.thrall_id] = (cat, tool or "NONE")
                        logger.info(
                            "Queued chained [GATHER: %s] (%s) for %s to start on arrival at %s",
                            cat,
                            tool or "unarmed",
                            thrall.thrall_name,
                            thrall.target_location_name or "destination",
                        )
                    else:
                        self._pending_gather_after_move.pop(thrall.thrall_id, None)
                        outbox_cmds.append(
                            OutboxCommand(
                                command_type="GATHER_RESOURCE",
                                thrall_id=thrall.thrall_id,
                                payload={
                                    "category": cat,
                                    "tool_name": tool or "NONE",
                                },
                            )
                        )

        # Workstation / Chest item transfers ([STORE: ...] / [TAKE: ...], supports multiple tags per reply!)
        if self.config.allow_thrall_crafting and not mounted_hold:
            store_list = action.stores or ([action.store] if action.store else [])
            for item_q, station_q, qty in store_list:
                resolved_item = self.crafting_catalog.resolve_item_template_id(item_q)
                if resolved_item is not None:
                    tpl_id, canon_name = resolved_item
                    norm_station = build_station_query_spec(station_q, thrall.nearby_objects)
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="TRANSFER_ITEM",
                            thrall_id=thrall.thrall_id,
                            payload={
                                "direction": "STORE",
                                "station_query": norm_station,
                                "item_template_id": tpl_id,
                                "quantity": qty,
                                "item_name": canon_name,
                            },
                        )
                    )
                else:
                    logger.warning("Unknown item %r in [STORE:] for %s.", item_q, thrall.thrall_name)

            take_list = action.takes or ([action.take] if action.take else [])
            for item_q, station_q, qty in take_list:
                resolved_item = self.crafting_catalog.resolve_item_template_id(item_q)
                if resolved_item is not None:
                    tpl_id, canon_name = resolved_item
                    norm_station = build_station_query_spec(station_q, thrall.nearby_objects)
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="TRANSFER_ITEM",
                            thrall_id=thrall.thrall_id,
                            payload={
                                "direction": "TAKE",
                                "station_query": norm_station,
                                "item_template_id": tpl_id,
                                "quantity": qty,
                                "item_name": canon_name,
                            },
                        )
                    )
                else:
                    logger.warning("Unknown item %r in [TAKE:] for %s.", item_q, thrall.thrall_name)

            if action.craft:
                recipe_q, count, station_override = action.craft
                resolved_recipe = self.crafting_catalog.resolve_recipe(
                    recipe_q, station_override=station_override
                )
                if resolved_recipe is not None:
                    if thrall.mode == ThrallMode.FOLLOW:
                        thrall.mode = ThrallMode.AUTONOMOUS
                    thrall.active_pose = ""
                    self._clear_partner_link(thrall)
                    norm_craft_station = build_station_query_spec(
                        resolved_recipe.station_hint, thrall.nearby_objects
                    )
                    outbox_cmds.append(
                        OutboxCommand(
                            command_type="CRAFT_ITEM",
                            thrall_id=thrall.thrall_id,
                            payload={
                                "station_query": norm_craft_station,
                                "recipe_id": resolved_recipe.output_item_id,
                                "count": count,
                                "ingredients_csv": resolved_recipe.ingredients_csv,
                                "recipe_label": resolved_recipe.name,
                            },
                        )
                    )
                else:
                    logger.warning(
                        "Unknown recipe %r in [CRAFT:] for %s.", recipe_q, thrall.thrall_name
                    )

        # Songweaver autonomous Kin casting ([SING: ...]) — requires Lute or Resonance Stone equipped or in backpack!
        kin_spell_outcome: SpellOutcome | None = None
        if self.songweaver_addon_active and action.sing:
            raw_song = action.sing.strip()
            caster_style = get_caster_style((thrall.equipped_weapon, *thrall.inventory))
            if not raw_song:
                pass
            elif caster_style is None:
                logger.info(
                    "Ignored [SING: %r] from %s: no Lute or Resonance Stone in inventory (%r).",
                    raw_song,
                    thrall.thrall_name,
                    thrall.inventory,
                )
            else:
                caster_key = f"kin:{thrall.thrall_id}"
                rem_cd = self.songweaver.check_cooldown(caster_key, is_kin=True)
                if rem_cd > 0.0:
                    logger.info(
                        "Ignored [SING: %r] from %s: Kin Songweaver cooldown active (%.1fs left).",
                        raw_song,
                        thrall.thrall_name,
                        rem_cd,
                    )
                else:
                    peer_pairs = self.registry.find_nearby(
                        thrall.current_pos,
                        self.config.kin_chat_radius_units,
                        exclude_thrall_id=thrall.thrall_id,
                        exclude_kin_id=thrall.kin_id,
                        only_online=True,
                    )
                    ally_names = [peer.thrall_name for peer, _ in peer_pairs]
                    if thrall.last_chat_player_name:
                        ally_names.insert(0, thrall.last_chat_player_name)

                    effective_song = raw_song
                    if thrall.combat_tactics in ("KO_NAMED", "KO_TARGET", "KO_ALL"):
                        cap_who = thrall.combat_tactics_target or "named thralls"
                        effective_song = f"{raw_song} (non-lethal: protect/knock out {cap_who}, avoid lethal AoE)"
                    kin_spell_outcome = await self.songweaver.adjudicate_song(
                        caster_key=caster_key,
                        caster_name=thrall.thrall_name,
                        song_query=effective_song,
                        caster_style=caster_style,
                        location_label=self.locations.describe_position(
                            thrall.current_pos, owner_id=thrall.owner_steam_id
                        ),
                        time_of_day=current_time_of_day(),
                        nearby_allies=ally_names,
                        nearby_objects=thrall.nearby_objects,
                        known_locations=self.locations.names_for(thrall.owner_steam_id),
                    )

                    # Optional DD visual polish: play DD 'Play Lute' pose if DD addon is active and no explicit pose
                    if self.dd_addon_active and caster_style == "lute" and not action.pose:
                        lute_pose = self.dd_catalog.resolve_solo_pose("Play Lute")
                        if lute_pose is not None:
                            outbox_cmds.append(
                                OutboxCommand(
                                    command_type="PLAY_POSE",
                                    thrall_id=thrall.thrall_id,
                                    payload={
                                        "layer": "POSE",
                                        "montage": lute_pose.asset_path,
                                        "label": lute_pose.name,
                                    },
                                )
                            )

        if action.chat_text:
            outbox_cmds.append(
                OutboxCommand(
                    command_type="LOCAL_CHAT",
                    thrall_id=thrall.thrall_id,
                    payload={
                        "thrall_name": thrall.thrall_name,
                        "message": action.chat_text,
                        "pos": thrall.current_pos.model_dump(),
                    },
                )
            )

        self.registry.save()
        emitted = await self.ipc_bridge.emit_for_thrall(thrall, outbox_cmds)

        # Broadcast autonomous Kin spellsong outcome & notify nearby peers
        if kin_spell_outcome is not None:
            peer_kins = [
                peer
                for peer, _ in self.registry.find_nearby(
                    thrall.current_pos,
                    self.config.kin_chat_radius_units,
                    exclude_thrall_id=thrall.thrall_id,
                    exclude_kin_id=thrall.kin_id,
                    only_online=True,
                )
            ]
            spell_cmds = await self._broadcast_spell_outcome(
                outcome=kin_spell_outcome,
                caster_type="THRALL",
                caster_id=thrall.thrall_id,
                anchor_thrall_id=thrall.thrall_id,
                caster_pos=thrall.current_pos,
                notify_kins=peer_kins,
                now=now,
                owner_id=thrall.owner_steam_id,
            )
            emitted.extend(spell_cmds)

        # Always route Kin-to-Kin proximity chat in Python (even when 0 players are online)
        forwarded_ids: list[str] = []
        if action.chat_text:
            forwarded_ids = self.route_kin_chat(
                thrall,
                action.chat_text,
                partner_scene_note=partner_scene_note_for_kin,
            )

        # If Kin A initiated a partner scene with Kin B silently (or outside chat routing),
        # still notify Kin B so they are aware of the active 2-actor scene!
        if (
            partner_scene_note_for_kin is not None
            and partner_scene_note_for_kin[0] not in forwarded_ids
        ):
            p_id, scene_lbl = partner_scene_note_for_kin
            partner_kin = self.registry.get(p_id)
            if partner_kin is not None and partner_kin.is_online:
                self._notify_kin_partner_scene(thrall, partner_kin, scene_lbl)

        return emitted

    # ------------------------------------------------------------------
    # Kin-to-Kin Proximity Router & Anti-Loop Guardrails
    # ------------------------------------------------------------------

    def _reset_pair_state(self, kin_a: ThrallRecord, kin_b: ThrallRecord) -> None:
        kin_a.conversation_turns[kin_b.thrall_id] = 0
        kin_b.conversation_turns[kin_a.thrall_id] = 0
        kin_a.conversation_cooldown_until.pop(kin_b.thrall_id, None)
        kin_b.conversation_cooldown_until.pop(kin_a.thrall_id, None)

    def _reset_all_pairs_for_thrall(self, thrall: ThrallRecord) -> None:
        thrall.conversation_turns.clear()
        thrall.conversation_cooldown_until.clear()
        for peer in self.registry.all():
            if peer.thrall_id != thrall.thrall_id:
                peer.conversation_turns.pop(thrall.thrall_id, None)
                peer.conversation_cooldown_until.pop(thrall.thrall_id, None)

    def cleanup_expired_cooldowns(self, now: float | None = None) -> bool:
        """Reset pair ``conversation_turns`` once a 5-minute cooldown expires."""
        ts = now if now is not None else self._clock()
        dirty = False
        for thrall in self.registry.all():
            expired_peers = [
                peer_id
                for peer_id, until_ts in thrall.conversation_cooldown_until.items()
                if ts >= until_ts
            ]
            for peer_id in expired_peers:
                thrall.conversation_cooldown_until.pop(peer_id, None)
                thrall.conversation_turns[peer_id] = 0
                peer = self.registry.get(peer_id)
                if peer is not None:
                    peer.conversation_cooldown_until.pop(thrall.thrall_id, None)
                    peer.conversation_turns[thrall.thrall_id] = 0
                logger.info(
                    "Kin-to-Kin cooldown expired between %s and %s; conversation turns reset.",
                    thrall.thrall_id,
                    peer_id,
                )
                dirty = True
        return dirty

    def _notify_kin_partner_equip(
        self,
        initiator: ThrallRecord,
        partner: ThrallRecord,
        item_name: str,
    ) -> bool:
        """Inform *partner* Kin that *initiator* physically equipped an item/restraint onto them."""
        prompt = (
            f'[World Action]: {initiator.thrall_name} took "{item_name}" from their inventory '
            "and fastened/equipped it onto you! React in character."
        )
        self.enqueue_prompt(partner.thrall_id, prompt, source="kin_partner_equip")
        logger.info(
            "Notified partner Kin %s <- %s of equipped item %r",
            partner.thrall_name,
            initiator.thrall_name,
            item_name,
        )
        return True

    def _notify_kin_partner_scene(
        self,
        initiator: ThrallRecord,
        partner: ThrallRecord,
        scene_label: str,
    ) -> bool:
        """Inform *partner* Kin that *initiator* pulled them into a 2-actor scene (anti-loop gated)."""
        now = self._clock()
        cooldown_until = max(
            initiator.conversation_cooldown_until.get(partner.thrall_id, 0.0),
            partner.conversation_cooldown_until.get(initiator.thrall_id, 0.0),
        )
        if cooldown_until > 0.0 and now >= cooldown_until:
            self._reset_pair_state(initiator, partner)
            cooldown_until = 0.0

        current_turns = max(
            initiator.conversation_turns.get(partner.thrall_id, 0),
            partner.conversation_turns.get(initiator.thrall_id, 0),
        )
        if current_turns >= self.config.kin_chat_max_turns:
            return False

        next_turns = current_turns + 1
        initiator.conversation_turns[partner.thrall_id] = next_turns
        partner.conversation_turns[initiator.thrall_id] = next_turns
        self.registry.save()

        prompt = (
            f'[World Action]: {initiator.thrall_name} moved close and started a 2-actor pose/scene '
            f'with you: "{scene_label}". You are now in this pose together (you can react in character, '
            "change your [FACE: ...], switch poses, or use [POSE: Stop] to end it)."
        )
        self.enqueue_prompt(partner.thrall_id, prompt, source="kin_partner_pose")
        logger.info(
            "Notified partner Kin %s <- %s of 2-actor scene %r (turn=%d/%d)",
            partner.thrall_name,
            initiator.thrall_name,
            scene_label,
            next_turns,
            self.config.kin_chat_max_turns,
        )
        return True

    def route_kin_chat(
        self,
        speaker: ThrallRecord,
        chat_text: str,
        *,
        partner_scene_note: tuple[str, str] | None = None,
    ) -> list[str]:
        """Forward ``chat_text`` to all registered Kins within 3000 UE units with anti-loop caps.

        Returns the list of recipient ``thrall_id``s that received the forwarded prompt.
        """
        now = self._clock()
        nearby = self.registry.find_nearby(
            speaker.current_pos,
            self.config.kin_chat_radius_units,
            exclude_thrall_id=speaker.thrall_id,
            exclude_kin_id=speaker.kin_id,
            only_online=True,
        )
        if not nearby:
            return []

        forwarded_to: list[str] = []
        dirty = False

        for listener, dist in nearby:
            # First check if a previous 5-minute cooldown has already elapsed
            cooldown_until = max(
                speaker.conversation_cooldown_until.get(listener.thrall_id, 0.0),
                listener.conversation_cooldown_until.get(speaker.thrall_id, 0.0),
            )
            if cooldown_until > 0.0 and now >= cooldown_until:
                self._reset_pair_state(speaker, listener)
                cooldown_until = 0.0
                dirty = True

            current_turns = max(
                speaker.conversation_turns.get(listener.thrall_id, 0),
                listener.conversation_turns.get(speaker.thrall_id, 0),
            )

            # Anti-loop guardrail: stop forwarding at >= 5 turns and enforce 5-min cooldown
            if current_turns >= self.config.kin_chat_max_turns:
                if cooldown_until <= 0.0:
                    new_until = now + self.config.kin_chat_cooldown_sec
                    speaker.conversation_cooldown_until[listener.thrall_id] = new_until
                    listener.conversation_cooldown_until[speaker.thrall_id] = new_until
                    dirty = True
                    logger.info(
                        "Anti-loop cutoff reached (%d turns) for pair (%s, %s); "
                        "pausing Kin-to-Kin forwarding for %.0fs.",
                        current_turns,
                        speaker.thrall_name,
                        listener.thrall_name,
                        self.config.kin_chat_cooldown_sec,
                    )
                else:
                    logger.debug(
                        "Kin-to-Kin pair (%s, %s) in anti-loop cooldown (%.0fs left).",
                        speaker.thrall_name,
                        listener.thrall_name,
                        max(0.0, cooldown_until - now),
                    )
                continue

            next_turns = current_turns + 1
            speaker.conversation_turns[listener.thrall_id] = next_turns
            listener.conversation_turns[speaker.thrall_id] = next_turns
            dirty = True

            speaker_label = speaker.thrall_name
            if speaker.thrall_name.strip().lower() == listener.thrall_name.strip().lower():
                if speaker.owner_steam_id and speaker.owner_steam_id != listener.owner_steam_id:
                    speaker_label = f"{speaker.thrall_name} ({self._short_owner_label(speaker.owner_steam_id)}'s Kin)"
                else:
                    speaker_label = f"{speaker.thrall_name} (other Kin)"

            if partner_scene_note is not None and partner_scene_note[0] == listener.thrall_id:
                prompt = (
                    f'[Nearby companion {speaker_label} moves close, starts a 2-actor scene '
                    f'"{partner_scene_note[1]}" with you, and says]: {chat_text}'
                )
            elif abs(listener.current_pos.z - speaker.current_pos.z) >= FLOOR_HEIGHT_DIFF_UNITS:
                spk_lm = self.locations.nearest_personal_landmark(
                    speaker.current_pos, owner_id=listener.owner_steam_id
                )
                rel = describe_relative_position(
                    listener.current_pos, speaker.current_pos, landmark_label=spk_lm
                )
                prompt = f"[Companion {speaker_label} ({rel}) calls out]: {chat_text}"
            else:
                prompt = f"[Nearby companion {speaker_label} says]: {chat_text}"
            self.enqueue_prompt(listener.thrall_id, prompt, source="kin_chat")
            forwarded_to.append(listener.thrall_id)
            logger.info(
                "Routed Kin-to-Kin chat %s -> %s (dist=%.0f, turn=%d/%d)",
                speaker.thrall_name,
                listener.thrall_name,
                dist,
                next_turns,
                self.config.kin_chat_max_turns,
            )

        if dirty:
            self.registry.save()

        return forwarded_to

    # ------------------------------------------------------------------
    # Background Loop 1: Virtual Travel & World Simulator (every 5s)
    # ------------------------------------------------------------------

    def step_virtual_travel(self, dt_sec: float | None = None) -> list[str]:
        """Advance all hibernated AUTONOMOUS Kins toward their ``target_pos``.

        Returns the list of ``thrall_id``s that reached their destination on this step.
        """
        dt = dt_sec if dt_sec is not None else self.config.travel_tick_sec
        step_dist = self.config.travel_speed_units_per_sec * dt
        now = self._clock()

        dirty = self.cleanup_expired_cooldowns(now)
        arrived_ids: list[str] = []

        for thrall in self.registry.all():
            if (
                not thrall.is_online
                or thrall.mode != ThrallMode.AUTONOMOUS
                or thrall.target_pos is None
                or thrall.nearby_players_count > 0
            ):
                continue

            new_pos, arrived = thrall.current_pos.step_toward(
                thrall.target_pos, step_dist
            )
            thrall.current_pos = new_pos
            dirty = True

            if arrived:
                dest_label = thrall.target_location_name or new_pos.format_short()
                thrall.target_pos = None
                thrall.target_location_name = None
                thrall.last_active_ts = now
                arrived_ids.append(thrall.thrall_id)

                logger.info(
                    "Virtual travel arrival: %s (%s) reached %s %s",
                    thrall.thrall_name,
                    thrall.thrall_id,
                    dest_label,
                    new_pos.format_short(),
                )
                self.enqueue_prompt(
                    thrall.thrall_id,
                    (
                        f"[World Event]: You have arrived at {dest_label} "
                        f"{new_pos.format_short()}. Describe your arrival and decide "
                        "what to do next."
                    ),
                    source="travel_arrival",
                )
            else:
                remaining = thrall.current_pos.distance_to(thrall.target_pos)
                logger.debug(
                    "Virtual travel step: %s now at %s (%.0f UE units to %s)",
                    thrall.thrall_name,
                    new_pos.format_short(),
                    remaining,
                    thrall.target_location_name or thrall.target_pos.format_short(),
                )

        if dirty:
            self.registry.save()

        return arrived_ids

    async def virtual_travel_loop(self) -> None:
        """Periodic 5-second virtual travel and cooldown maintenance loop."""
        logger.info(
            "Virtual travel loop started (interval=%.1fs, speed=%.0f UE units/s).",
            self.config.travel_tick_sec,
            self.config.travel_speed_units_per_sec,
        )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.config.travel_tick_sec
                )
                break
            except asyncio.TimeoutError:
                pass

            try:
                self.step_virtual_travel(self.config.travel_tick_sec)
                await self.flush_timed_out_client_local_requests()
            except Exception:
                logger.exception("Error during virtual travel tick")

    # ------------------------------------------------------------------
    # Background Loop 2: 24/7 Idle Awareness Heartbeat
    # ------------------------------------------------------------------

    def run_heartbeat_pass(self, now: float | None = None) -> list[str]:
        """Wake any registered Kin that has been idle for >= ``HEARTBEAT_INTERVAL_SEC``."""
        ts = now if now is not None else self._clock()
        woken_ids: list[str] = []
        tod = current_time_of_day()

        for thrall in self.registry.all():
            if not thrall.is_online or thrall.is_mounted:
                continue
            idle_sec = ts - thrall.last_active_ts
            if idle_sec < self.config.heartbeat_interval_sec:
                continue

            loc_desc = self.locations.describe_position(
                thrall.current_pos, owner_id=thrall.owner_steam_id
            )
            nearby_pairs = self.registry.find_nearby(
                thrall.current_pos,
                self.config.kin_chat_radius_units,
                exclude_thrall_id=thrall.thrall_id,
                exclude_kin_id=thrall.kin_id,
                only_online=True,
            )
            nearby_formatted = self._format_nearby_companions_list(
                thrall, [peer for peer, _ in nearby_pairs[:6]]
            )
            nearby_str = (
                ", ".join(nearby_formatted)
                if nearby_formatted
                else "no other companions"
            )

            prompt = (
                f"[24/7 World Awareness Heartbeat]: It is {tod} in the Exiled Lands. "
                f"You are currently {loc_desc} {thrall.current_pos.format_short()} "
                f"in {thrall.mode.value} mode, holding {thrall.equipped_weapon}, with "
                f"{nearby_str} nearby. You may autonomously choose to travel to a "
                "landmark, switch mode or weapon, speak to a nearby companion, or "
                "remain on watch."
            )

            thrall.last_active_ts = ts
            self.enqueue_prompt(thrall.thrall_id, prompt, source="idle_heartbeat")
            woken_ids.append(thrall.thrall_id)
            logger.info(
                "Queued 24/7 idle heartbeat for %s (%s) after %.0fs idle",
                thrall.thrall_name,
                thrall.thrall_id,
                idle_sec,
            )

        if woken_ids:
            self.registry.save()

        return woken_ids

    async def heartbeat_loop(self) -> None:
        """Periodic idle heartbeat loop waking inactive Kins every ``HEARTBEAT_INTERVAL_SEC``."""
        # Check every min(60s, heartbeat_interval_sec) so idle Kins wake promptly
        check_interval = min(60.0, max(1.0, self.config.heartbeat_interval_sec))
        logger.info(
            "24/7 idle heartbeat loop started (heartbeat_interval=%.0fs, poll=%.0fs).",
            self.config.heartbeat_interval_sec,
            check_interval,
        )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=check_interval)
                break
            except asyncio.TimeoutError:
                pass

            try:
                self.run_heartbeat_pass()
            except Exception:
                logger.exception("Error during idle heartbeat pass")

    # ------------------------------------------------------------------
    # IPC Event Consumer Loop
    # ------------------------------------------------------------------

    async def ipc_inbox_loop(self) -> None:
        """Watch ``inbox.json`` and handle all incoming UE5 events."""
        logger.info("IPC inbox consumer loop started.")
        while not self._stop_event.is_set():
            try:
                events = await self.ipc_bridge.wait_for_events()
                for event in events:
                    await self.handle_event(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error processing IPC inbox events")
