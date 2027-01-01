"""Offline end-to-end simulation verifying conan_kindroid_bridge without UE5 or live API calls."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from config import BridgeConfig
from http_bridge import LocalHTTPBridge
from ipc_bridge import IPCBridge
from key_vault import KeyVault
from kindroid_client import KindroidClient
from models import InboxEvent, KeyHostingMode, Position, ThrallMode
from parser import parse_action_response, resolve_relative_move
from registry import KinRegistry, LocationDirectory, atomic_write_json
from world_engine import WorldEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("test_simulation")


class SimulatedClock:
    """Controllable wall-clock for deterministic cooldown & heartbeat testing."""

    def __init__(self, start_ts: float = 1_700_000_000.0) -> None:
        self.now = start_ts

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class MockKindroidClient(KindroidClient):
    """Deterministic in-memory Kindroid client recording all received prompts."""

    def __init__(self, responder: Any) -> None:
        super().__init__(api_key="kn_test_mock_key", cooldown_sec=0.0)
        self._responder = responder
        self.calls: list[tuple[str, str]] = []

    async def send_message(
        self, kin_id: str, message: str, *, api_key: str | None = None
    ) -> str:
        self.calls.append((kin_id, message))
        return self._responder(kin_id, message, len(self.calls))


def test_action_tag_parser() -> None:
    """Verify structured tag extraction, coordinate parsing, and clean text stripping."""
    raw = (
        'I tighten my grip on the hilt and scan the canyon rim. '
        '[CHAT: "Hold the ridge, exile! Wolves approach."] '
        "[MODE: AUTONOMOUS] [MOVE: Sepermeru] "
        "[EQUIP: Star Metal Bow] [TARGET: Hostile]"
    )
    cmd = parse_action_response(raw)
    assert cmd.chat_text == "Hold the ridge, exile! Wolves approach."
    assert cmd.mode == ThrallMode.AUTONOMOUS
    assert cmd.move_target == "Sepermeru"
    assert cmd.equip_item == "Star Metal Bow"
    assert cmd.combat_target == "Hostile"

    # Coordinate MOVE parsing + case-insensitive tags + stripped fallback
    coord_raw = 'Moving to the overlook now. [mode: follow] [move: -1200.5, 4500, 320.25] [target: passive]'
    cmd2 = parse_action_response(coord_raw)
    assert cmd2.chat_text == "Moving to the overlook now."
    assert cmd2.mode == ThrallMode.FOLLOW
    assert isinstance(cmd2.move_target, Position)
    assert cmd2.move_target == Position(x=-1200.5, y=4500.0, z=320.25)
    assert cmd2.combat_target == "Passive"

    # Pure tag reply should produce empty chat_text
    pure_tags = "[MODE: GUARD] [EQUIP: Iron Spear] [TARGET: Clear]"
    cmd3 = parse_action_response(pure_tags)
    assert cmd3.chat_text == ""
    assert cmd3.mode == ThrallMode.GUARD
    assert cmd3.equip_item == "Iron Spear"
    assert cmd3.combat_target == "Clear"

    # Oversized prompts must stay within Kindroid's 4000-char API limit
    from models import ThrallRecord
    from parser import build_system_prompt
    dummy_rec = ThrallRecord(
        thrall_id="t1",
        thrall_name="Clara",
        kin_id="k1",
        current_pos=Position(x=0.0, y=0.0, z=0.0),
    )
    huge_prompt = build_system_prompt(
        dummy_rec,
        "A" * 5000,
        location_label="at Base",
    )
    assert len(huge_prompt) <= 4000 and huge_prompt.endswith("...")

    logger.info("PASS: Action tag parser verified.")


async def test_kindroid_http_client_retries_and_cooldown() -> None:
    """Verify httpx request format, retry backoff on 500, and per-Kin cooldown."""
    attempts = 0
    seen_payloads: list[dict[str, Any]] = []
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        seen_auth.append(request.headers.get("Authorization", ""))
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        if attempts == 1:
            return httpx.Response(503, text="Service temporarily unavailable")
        return httpx.Response(
            200,
            json={"reply": '[CHAT: "Crom watches over us."]'},
        )

    transport = httpx.MockTransport(handler)
    async with KindroidClient(
        api_key="kn_unit_test_secret",
        api_url="https://api.kindroid.ai/v1/send-message",
        cooldown_sec=0.25,
        base_backoff_sec=0.05,
        max_retries=2,
        transport=transport,
    ) as client:
        t0 = time.monotonic()
        reply1 = await client.send_message("kin_test_1", "First prompt")
        assert reply1 == '[CHAT: "Crom watches over us."]'
        assert attempts == 2
        assert seen_auth[-1] == "Bearer kn_unit_test_secret"
        assert seen_payloads[-1] == {"ai_id": "kin_test_1", "message": "First prompt"}

        # Second call to same kin_id must enforce cooldown (~0.25s)
        t1 = time.monotonic()
        reply2 = await client.send_message("kin_test_1", "Second prompt")
        elapsed = time.monotonic() - t1
        assert reply2 == '[CHAT: "Crom watches over us."]'
        assert elapsed >= 0.20, f"Expected >=0.20s per-Kin cooldown, got {elapsed:.3f}s"
        assert (time.monotonic() - t0) >= 0.20

    logger.info("PASS: Kindroid HTTP client payload, retry, and per-Kin cooldown verified.")


async def test_full_world_simulation() -> None:
    """Simulate 2 Kins, player local chat, 5-turn anti-loop cap, virtual travel, and outbox."""
    project_root = Path(__file__).resolve().parent
    locations_src = project_root / "locations.json"

    with tempfile.TemporaryDirectory(prefix="conan_bridge_sim_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        ipc_dir = tmp_path / "ipc"
        registry_path = tmp_path / "kin_registry.json"

        config = BridgeConfig(
            kindroid_api_key="kn_sim_key",
            ipc_dir=ipc_dir,
            registry_path=registry_path,
            locations_path=locations_src,
            log_dir=tmp_path / "logs",
            heartbeat_interval_sec=900.0,
            travel_tick_sec=5.0,
            travel_speed_units_per_sec=450.0,
            kin_chat_radius_units=3000.0,
            kin_chat_max_turns=5,
            kin_chat_cooldown_sec=300.0,
            kin_api_cooldown_sec=0.0,
        )

        sim_clock = SimulatedClock()
        locations = LocationDirectory(config.locations_path)
        registry = KinRegistry(config.registry_path)
        ipc_bridge = IPCBridge(config.ipc_dir)

        kin_reply_counter = {"kin_aria_001": 0, "kin_kael_002": 0}
        force_travel_next = {"enabled": False}

        def mock_responder(kin_id: str, prompt: str, _call_num: int) -> str:
            kin_reply_counter[kin_id] += 1
            count = kin_reply_counter[kin_id]

            if force_travel_next["enabled"] and kin_id == "kin_aria_001":
                force_travel_next["enabled"] = False
                return (
                    '[CHAT: "Heading out to Sinner\'s Refuge to scout the caves."] '
                    "[MODE: AUTONOMOUS] [MOVE: Sinner's Refuge] [EQUIP: Hunting Bow]"
                )

            if "[World Event]: You have arrived at" in prompt:
                return '[CHAT: "Made it to Sinner\'s Refuge safe and sound."] [MODE: GUARD]'

            if "[24/7 World Awareness Heartbeat]" in prompt:
                return '[CHAT: "The desert wind is quiet tonight."]'

            if kin_id == "kin_aria_001" and count == 1:
                return (
                    '[CHAT: "Stay sharp, Kael—our exile just spoke up!"] '
                    "[EQUIP: Steel Greatsword] [TARGET: Hostile]"
                )

            speaker_label = "Aria" if kin_id == "kin_aria_001" else "Kael"
            return f'[CHAT: "{speaker_label} acknowledging turn {count} in the sands."]'

        kindroid = MockKindroidClient(mock_responder)
        engine = WorldEngine(
            config=config,
            registry=registry,
            locations=locations,
            kindroid=kindroid,
            ipc_bridge=ipc_bridge,
            clock=sim_clock,
        )

        # --------------------------------------------------------------
        # 1. Register two Kins near each other (1200 UE units apart < 3000)
        # --------------------------------------------------------------
        aria_start = Position(x=15200.0, y=236500.0, z=-19850.0)
        kael_start = Position(x=16400.0, y=236500.0, z=-19850.0)
        assert aria_start.distance_to(kael_start) == 1200.0

        atomic_write_json(
            ipc_bridge.inbox_path,
            [
                {
                    "event_type": "KIN_REGISTER",
                    "thrall_id": "thrall_aria",
                    "payload": {
                        "thrall_name": "Aria of the West",
                        "kin_id": "kin_aria_001",
                        "owner_steam_id": "76561198000000001",
                        "mode": "GUARD",
                        "current_pos": aria_start.model_dump(),
                        "equipped_weapon": "Iron Broadsword",
                        "nearby_players_count": 1,
                    },
                },
                {
                    "event_type": "KIN_REGISTER",
                    "thrall_id": "thrall_kael",
                    "payload": {
                        "thrall_name": "Kael the Hyborian",
                        "kin_id": "kin_kael_002",
                        "owner_steam_id": "76561198000000001",
                        "mode": "GUARD",
                        "current_pos": kael_start.model_dump(),
                        "equipped_weapon": "Steel Axe",
                        "nearby_players_count": 1,
                    },
                },
            ],
        )

        reg_events = ipc_bridge.read_and_clear_inbox()
        assert len(reg_events) == 2
        assert json.loads(ipc_bridge.inbox_path.read_text(encoding="utf-8")) == []
        for ev in reg_events:
            await engine.handle_event(ev)

        assert len(registry) == 2
        persisted = json.loads(registry_path.read_text(encoding="utf-8"))
        assert "thrall_aria" in persisted and "thrall_kael" in persisted
        logger.info("PASS: Registered 2 nearby Kins via inbox.json and persisted registry.")

        # --------------------------------------------------------------
        # 2. Player speaks in local chat -> Outbox emission + 5-turn Kin-to-Kin cap
        # --------------------------------------------------------------
        atomic_write_json(
            ipc_bridge.inbox_path,
            [
                {
                    "event_type": "PLAYER_CHAT",
                    "thrall_id": "thrall_aria",
                    "payload": {
                        "player_name": "ConanAdmin",
                        "message": "Aria, ready your blade and check in with Kael!",
                    },
                }
            ],
        )
        for ev in ipc_bridge.read_and_clear_inbox():
            await engine.handle_event(ev)

        # Drain all queued prompts:
        #   Job 1: Aria responds to player -> forwards to Kael (turn 1)
        #   Job 2: Kael responds -> forwards to Aria (turn 2)
        #   Job 3: Aria responds -> forwards to Kael (turn 3)
        #   Job 4: Kael responds -> forwards to Aria (turn 4)
        #   Job 5: Aria responds -> forwards to Kael (turn 5)
        #   Job 6: Kael responds -> BLOCKED by anti-loop guardrail (turns == 5 >= 5)!
        processed = await engine.drain_prompts(max_cycles=20)
        assert processed == 6, f"Expected 6 total prompt jobs (1 player + 5 Kin turns), got {processed}"

        aria = registry.get("thrall_aria")
        kael = registry.get("thrall_kael")
        assert aria is not None and kael is not None
        assert aria.equipped_weapon == "Steel Greatsword"
        assert aria.combat_target == "Hostile"
        assert aria.conversation_turns["thrall_kael"] == 5
        assert kael.conversation_turns["thrall_aria"] == 5
        assert aria.conversation_cooldown_until["thrall_kael"] == sim_clock.now + 300.0

        # Verify forwarded prompt format included "[Nearby companion <Name> says]:"
        routed_prompts = [
            msg
            for _, msg in kindroid.calls
            if "[Nearby companion Aria of the West says]: Stay sharp, Kael" in msg
        ]
        assert len(routed_prompts) == 1

        # Verify outbox.json received EQUIP_WEAPON, SET_TARGET, and LOCAL_CHAT commands
        outbox_cmds = ipc_bridge.read_outbox()
        cmd_types = [c.command_type for c in outbox_cmds]
        assert "EQUIP_WEAPON" in cmd_types
        assert "SET_TARGET" in cmd_types
        assert cmd_types.count("LOCAL_CHAT") == 6
        logger.info(
            "PASS: Player chat, outbox.json commands (%d), and 5-turn anti-loop cutoff verified.",
            len(outbox_cmds),
        )

        # Verify 5-minute cooldown resets pair turns after 301s
        sim_clock.advance(301.0)
        engine.step_virtual_travel(5.0)
        assert aria.conversation_turns["thrall_kael"] == 0
        assert "thrall_kael" not in aria.conversation_cooldown_until
        logger.info("PASS: 5-minute Kin-to-Kin cooldown expiry reset verified.")

        # --------------------------------------------------------------
        # 3. Unloaded Autonomous Virtual Travel + Zero-Server-Load Outbox Gating
        # --------------------------------------------------------------
        # Clear outbox (simulate UE5 server consuming it)
        atomic_write_json(ipc_bridge.outbox_path, [])

        # Players leave both thralls' sectors
        atomic_write_json(
            ipc_bridge.inbox_path,
            [
                {
                    "event_type": "PLAYER_PROXIMITY_UPDATE",
                    "thrall_id": "thrall_aria",
                    "payload": {"nearby_players_count": 0},
                },
                {
                    "event_type": "PLAYER_PROXIMITY_UPDATE",
                    "thrall_id": "thrall_kael",
                    "payload": {"nearby_players_count": 0},
                },
            ],
        )
        for ev in ipc_bridge.read_and_clear_inbox():
            await engine.handle_event(ev)

        assert aria.nearby_players_count == 0
        assert kael.nearby_players_count == 0

        # Trigger Aria to switch to AUTONOMOUS and travel to Sinner's Refuge while unloaded
        force_travel_next["enabled"] = True
        engine.enqueue_prompt("thrall_aria", "Decide where to patrol next.", source="test")
        await engine.drain_prompts(max_cycles=10)

        assert aria.mode == ThrallMode.AUTONOMOUS
        assert aria.equipped_weapon == "Hunting Bow"
        assert aria.target_location_name == "Sinner's Refuge"
        assert aria.target_pos == locations.resolve("Sinner's Refuge")[1]  # type: ignore[index]

        # Optimization rule check: ZERO commands written to outbox.json while nearby_players_count == 0
        assert ipc_bridge.read_outbox() == [], (
            "Expected empty outbox.json while thralls have nearby_players_count == 0"
        )
        logger.info("PASS: Zero-server-load outbox suppression verified while unloaded.")

        # Step virtual travel 1 tick (5 seconds * 450 UE units/sec = 2250 UE units)
        before_pos = aria.current_pos.model_copy()
        arrived = engine.step_virtual_travel(5.0)
        assert arrived == []
        moved_dist = before_pos.distance_to(aria.current_pos)
        assert abs(moved_dist - 2250.0) < 1.0, f"Expected 2250 UE step, got {moved_dist:.2f}"
        logger.info(
            "PASS: Virtual travel stepped %.1f UE units to %s purely in Python.",
            moved_dist,
            aria.current_pos.format_short(),
        )

        # --------------------------------------------------------------
        # 4. Player enters sector -> Single SPAWN_OR_TELEPORT sync packet
        # --------------------------------------------------------------
        mid_journey_pos = aria.current_pos.model_copy()
        atomic_write_json(
            ipc_bridge.inbox_path,
            [
                {
                    "event_type": "PLAYER_PROXIMITY_UPDATE",
                    "thrall_id": "thrall_aria",
                    "payload": {"nearby_players_count": 1},
                }
            ],
        )
        for ev in ipc_bridge.read_and_clear_inbox():
            await engine.handle_event(ev)

        sync_cmds = ipc_bridge.read_outbox()
        spawn_cmds = [c for c in sync_cmds if c.command_type == "SPAWN_OR_TELEPORT"]
        assert len(spawn_cmds) == 1
        assert spawn_cmds[0].thrall_id == "thrall_aria"
        assert Position.model_validate(spawn_cmds[0].payload["pos"]) == mid_journey_pos
        assert spawn_cmds[0].payload["mode"] == "AUTONOMOUS"
        assert spawn_cmds[0].payload["equipped_weapon"] == "Hunting Bow"
        logger.info("PASS: SPAWN_OR_TELEPORT emitted with exact virtual coordinates & gear.")

        # --------------------------------------------------------------
        # 5. Complete virtual travel until arrival -> triggers arrival awareness prompt
        # --------------------------------------------------------------
        atomic_write_json(
            ipc_bridge.inbox_path,
            [
                {
                    "event_type": "PLAYER_PROXIMITY_UPDATE",
                    "thrall_id": "thrall_aria",
                    "payload": {"nearby_players_count": 0},
                }
            ],
        )
        for ev in ipc_bridge.read_and_clear_inbox():
            await engine.handle_event(ev)

        ticks = 0
        while aria.target_pos is not None and ticks < 100:
            arrived = engine.step_virtual_travel(5.0)
            ticks += 1
            if "thrall_aria" in arrived:
                break

        expected_dest = locations.resolve("Sinner's Refuge")[1]  # type: ignore[index]
        assert aria.target_pos is None
        assert aria.current_pos == expected_dest

        # Drain the automatically queued arrival prompt
        arrival_processed = await engine.drain_prompts(max_cycles=5)
        assert arrival_processed >= 1
        assert aria.mode == ThrallMode.GUARD  # From mock arrival reply "[MODE: GUARD]"
        logger.info(
            "PASS: Virtual arrival at Sinner's Refuge after %d ticks triggered awareness prompt.",
            ticks,
        )

        # --------------------------------------------------------------
        # 6. 24/7 Idle Heartbeat Loop
        # --------------------------------------------------------------
        sim_clock.advance(config.heartbeat_interval_sec + 10.0)
        woken = engine.run_heartbeat_pass()
        assert set(woken) == {"thrall_aria", "thrall_kael"}
        hb_processed = await engine.drain_prompts(max_cycles=10)
        assert hb_processed >= 2
        logger.info("PASS: 24/7 idle heartbeat woke %d inactive Kins.", len(woken))

        await kindroid.aclose()


async def test_localhost_http_bridge() -> None:
    """Verify UE5 Start Http Request endpoints: /health, POST /inbox, GET /outbox/lines, GET /outbox."""
    project_root = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="conan_bridge_http_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        config = BridgeConfig(
            kindroid_api_key="kn_http_test",
            ipc_dir=tmp_path / "ipc",
            registry_path=tmp_path / "kin_registry.json",
            locations_path=project_root / "locations.json",
            log_dir=tmp_path / "logs",
            kin_api_cooldown_sec=0.0,
        )
        locations = LocationDirectory(config.locations_path)
        registry = KinRegistry(config.registry_path)
        ipc_bridge = IPCBridge(config.ipc_dir)

        def mock_resp(_kin_id: str, _msg: str, _n: int) -> str:
            return '[CHAT: "Steel is ready!"] [EQUIP: Steel Sword] [MODE: GUARD]'

        kindroid = MockKindroidClient(mock_resp)
        engine = WorldEngine(config, registry, locations, kindroid, ipc_bridge)
        http_bridge = LocalHTTPBridge(engine, ipc_bridge, host="127.0.0.1", port=0)
        await http_bridge.start()
        base_url = f"http://127.0.0.1:{http_bridge.bound_port}"

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r_health = await client.get(f"{base_url}/health")
                assert r_health.status_code == 200
                assert r_health.json()["status"] == "ok"

                # Register a thrall via POST /inbox (exact UE5 Start Http Request payload)
                r_reg = await client.post(
                    f"{base_url}/inbox",
                    json={
                        "event_type": "KIN_REGISTER",
                        "thrall_id": "thrall_http_1",
                        "payload": {
                            "thrall_name": "Lianeele",
                            "kin_id": "kin_lianeele_01",
                            "owner_steam_id": "76561198000000001",
                            "mode": "GUARD",
                            "current_pos": {"x": 100.0, "y": 200.0, "z": 300.0},
                            "equipped_weapon": "Fists",
                            "nearby_players_count": 1,
                        },
                    },
                )
                assert r_reg.status_code == 200
                assert r_reg.json()["accepted"] == 1
                assert registry.get("thrall_http_1") is not None

                # Send PLAYER_CHAT via POST /inbox
                r_chat = await client.post(
                    f"{base_url}/inbox",
                    json={
                        "event_type": "PLAYER_CHAT",
                        "thrall_id": "thrall_http_1",
                        "payload": {
                            "player_name": "Conan",
                            "message": "Draw your blade!",
                        },
                    },
                )
                assert r_chat.status_code == 200
                await engine.drain_prompts(max_cycles=5)

                # Drain commands via GET /outbox/lines (zero-JSON ~~ + | format for UE5)
                r_lines = await client.get(f"{base_url}/outbox/lines")
                assert r_lines.status_code == 200
                lines = [ln for ln in r_lines.text.split("~~") if ln.strip()]
                assert "SET_MODE|thrall_http_1|GUARD" in lines
                assert "EQUIP_WEAPON|thrall_http_1|Steel Sword" in lines
                assert "LOCAL_CHAT|thrall_http_1|Lianeele|Steel is ready!" in lines

                # Subsequent GET /outbox must be drained/empty
                r_empty = await client.get(f"{base_url}/outbox")
                assert r_empty.status_code == 200
                assert r_empty.json() == {"commands": []}

                # Verify GET /bootstrap & GET /bootstrap/lines for post-restart auto-rebind
                r_boot_json = await client.get(f"{base_url}/bootstrap")
                assert r_boot_json.status_code == 200
                boot_kins = r_boot_json.json()["kins"]
                assert len(boot_kins) == 1
                assert boot_kins[0]["kin_id"] == "kin_lianeele_01"
                assert boot_kins[0]["thrall_name"] == "Lianeele"
                assert "api_key" not in boot_kins[0]

                r_boot_lines = await client.get(f"{base_url}/bootstrap/lines")
                assert r_boot_lines.status_code == 200
                boot_parts = r_boot_lines.text.split("|")
                assert len(boot_parts) == 10
                assert boot_parts[0] == "kin_lianeele_01"
                assert boot_parts[1] == "Lianeele"
                assert boot_parts[2] == "76561198000000001"
                assert boot_parts[3] == "SERVER_24_7"
                assert boot_parts[4] == "GUARD"
                assert boot_parts[8] == "Steel Sword"

                # Simulate Conan server restart: same Kin auto-rebinds under a brand-new actor ID
                r_rebind = await client.post(
                    f"{base_url}/inbox",
                    json={
                        "event_type": "KIN_REGISTER",
                        "thrall_id": "thrall_http_post_restart_99",
                        "payload": {
                            "thrall_name": "Lianeele",
                            "kin_id": "kin_lianeele_01",
                            "owner_steam_id": "76561198000000001",
                            "key_mode": "SERVER_24_7",
                            "mode": "GUARD",
                            "current_pos": {"x": 100.0, "y": 200.0, "z": 300.0},
                            "equipped_weapon": "Steel Sword",
                            "combat_target": "Hostile",
                            "nearby_players_count": 1,
                            "auto_rebind": True,
                        },
                    },
                )
                assert r_rebind.status_code == 200
                assert len(registry) == 1
                assert registry.get("thrall_http_1") is None
                rebound = registry.get("thrall_http_post_restart_99")
                assert rebound is not None
                assert rebound.is_online
                assert rebound.key_mode == KeyHostingMode.SERVER_24_7

            logger.info("PASS: Localhost HTTP bridge (/health, /bootstrap/lines, /inbox, /outbox/lines, /outbox) verified.")
        finally:
            await http_bridge.stop()
            await kindroid.aclose()


async def test_dedup_relative_move_and_client_local_mode() -> None:
    """Verify ghost deduplication on rename/reconnect, local relative moves, and CLIENT_LOCAL privacy mode."""
    origin = Position(x=1000.0, y=2000.0, z=50.0)
    north_res = resolve_relative_move("NORTH 15m", origin)
    assert north_res is not None
    assert north_res[1].x == 1000.0 and north_res[1].y == 500.0 and north_res[1].z == 50.0
    wander_res = resolve_relative_move("WANDER", origin)
    assert wander_res is not None
    dist = origin.distance_2d(wander_res[1])
    assert 440.0 <= dist <= 1110.0

    with tempfile.TemporaryDirectory(prefix="conan_kin_v2_") as tmp_dir:
        tmp = Path(tmp_dir)
        config = BridgeConfig(
            kindroid_api_key="kn_server_default",
            ipc_dir=tmp / "ipc",
            registry_path=tmp / "kin_registry.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            heartbeat_interval_sec=900.0,
            kin_chat_radius_units=3000.0,
        )
        registry = KinRegistry(config.registry_path)
        locations = LocationDirectory(config.locations_path)
        ipc_bridge = IPCBridge(config.ipc_dir)
        key_vault = KeyVault(tmp / "player_api_keys.json")
        fake_now = [10_000.0]

        def mock_resp(_kin_id: str, _msg: str, _n: int) -> str:
            return '[CHAT: "Scouting north!"] [MOVE: NORTH 15m]'

        kindroid = MockKindroidClient(mock_resp)
        engine = WorldEngine(
            config,
            registry,
            locations,
            kindroid,
            ipc_bridge,
            key_vault=key_vault,
            clock=lambda: fake_now[0],
        )

        try:
            # A. Register thrall under old runtime ID, then re-register same kin_id under new ID + new name
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="Thrall_Old_0",
                    payload={
                        "thrall_name": "Sonja the Strider",
                        "kin_id": "kin_ashley_01",
                        "owner_steam_id": "player_A",
                        "api_key": "kn_player_a_secret_key",
                        "mode": "FOLLOW",
                        "current_pos": {"x": 1000.0, "y": 2000.0, "z": 50.0},
                        "nearby_players_count": 1,
                    },
                )
            )
            assert len(registry) == 1
            assert key_vault.resolve_key(owner_id="player_A") == "kn_player_a_secret_key"

            # Re-register same kin_id with new actor ID, renamed name, AND changed Funcom suffix
            # -> old ghost MUST still disappear even when owner_steam_id suffix differs
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="Thrall_New_99",
                    payload={
                        "thrall_name": "Ashley",
                        "kin_id": "kin_ashley_01",
                        "owner_steam_id": "player_A#06087",
                        "mode": "FOLLOW",
                        "current_pos": {"x": 1000.0, "y": 2000.0, "z": 50.0},
                        "nearby_players_count": 1,
                    },
                )
            )
            assert len(registry) == 1, f"Expected deduplicated registry size 1, got {len(registry)}"
            assert registry.get("Thrall_Old_0") is None
            assert registry.get("Thrall_New_99") is not None
            assert registry.get("Thrall_New_99").thrall_name == "Ashley"

            # Also verify KinRegistry.load() prunes stale duplicate kin_id entries on startup
            dup_path = tmp / "dup_registry.json"
            dup_path.write_text(
                json.dumps(
                    {
                        "Thrall_Ghost_1": {
                            "thrall_id": "Thrall_Ghost_1",
                            "thrall_name": "Ashley",
                            "kin_id": "kin_ashley_01",
                            "owner_steam_id": "wyldcat#88664",
                            "last_active_ts": 100.0,
                        },
                        "Thrall_Live_2": {
                            "thrall_id": "Thrall_Live_2",
                            "thrall_name": "Ashley",
                            "kin_id": "kin_ashley_01",
                            "owner_steam_id": "wyldcat#06087",
                            "last_active_ts": 500.0,
                        },
                    }
                ),
                encoding="utf-8",
            )
            cleaned_reg = KinRegistry(dup_path)
            assert len(cleaned_reg) == 1, f"Expected startup dedup size 1, got {len(cleaned_reg)}"
            assert cleaned_reg.get("Thrall_Ghost_1") is None
            assert cleaned_reg.get("Thrall_Live_2") is not None

            # Live rename via STATE_SYNC
            await engine.handle_event(
                InboxEvent(
                    event_type="STATE_SYNC",
                    thrall_id="Thrall_New_99",
                    payload={"thrall_name": "Ashley the Bold"},
                )
            )
            assert registry.get("Thrall_New_99").thrall_name == "Ashley the Bold"

            # B. Thrall in FOLLOW mode emits [MOVE: NORTH 15m] -> auto-switches to AUTONOMOUS + emits SET_MODE + MOVE_TO
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_New_99",
                    payload={"player_name": "Exile", "message": "Scout north for me!"},
                )
            )
            await engine.drain_prompts(max_cycles=5)
            cmds = await ipc_bridge.drain_outbox()
            cmd_types = [c.command_type for c in cmds]
            assert "SET_MODE" in cmd_types and "MOVE_TO" in cmd_types
            set_mode_cmd = next(c for c in cmds if c.command_type == "SET_MODE")
            move_cmd = next(c for c in cmds if c.command_type == "MOVE_TO")
            assert set_mode_cmd.payload["mode"] == "AUTONOMOUS"
            assert move_cmd.payload["pos"]["y"] == 500.0
            assert registry.get("Thrall_New_99").mode == ThrallMode.AUTONOMOUS

            # B2. Combined EQUIP + TARGET + MODE + MOVE + CHAT must emit EQUIP_WEAPON,
            # SET_TARGET, and SET_MODE before MOVE_TO so weapon/stance changes don't cancel UE5 MoveTo.
            combined = parse_action_response(
                '[CHAT: "Northwest. On it."] [EQUIP: Star Metal Great Sword] '
                "[MODE: AUTONOMOUS] [MOVE: NW 30m] [TARGET: Hostile]"
            )
            await engine.apply_action_command(registry.get("Thrall_New_99"), combined)
            ordered_cmds = await ipc_bridge.drain_outbox()
            ordered_types = [c.command_type for c in ordered_cmds]
            assert ordered_types == [
                "EQUIP_WEAPON",
                "SET_TARGET",
                "SET_MODE",
                "MOVE_TO",
                "LOCAL_CHAT",
            ], f"Unexpected command order: {ordered_types}"

            # C. Switch to CLIENT_LOCAL privacy mode -> revokes server key, delegates prompt to client, goes offline on quit
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="Thrall_New_99",
                    payload={
                        "thrall_name": "Ashley the Bold",
                        "kin_id": "kin_ashley_01",
                        "owner_steam_id": "player_A",
                        "client_local": True,
                        "mode": "GUARD",
                        "current_pos": {"x": 1000.0, "y": 2000.0, "z": 50.0},
                        "nearby_players_count": 1,
                    },
                )
            )
            assert registry.get("Thrall_New_99").key_mode == KeyHostingMode.CLIENT_LOCAL
            assert key_vault.resolve_key(owner_id="player_A", default="") == ""

            calls_before = len(kindroid.calls)
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_New_99",
                    payload={"player_name": "Exile", "message": "Can you hear me privately?"},
                )
            )
            await engine.drain_prompts(max_cycles=5)
            assert len(kindroid.calls) == calls_before
            req_cmds = [c for c in await ipc_bridge.drain_outbox() if c.command_type == "CLIENT_KINDROID_REQUEST"]
            assert len(req_cmds) == 1
            assert req_cmds[0].command_type == "CLIENT_KINDROID_REQUEST"
            assert req_cmds[0].payload["owner_steam_id"] == "player_A"
            assert req_cmds[0].payload["kin_id"] == "kin_ashley_01"

            # Client submits STATE_SYNC with nearby_objects, then replies with [USE: Bed] [EMOTE: Sleep]
            await engine.handle_event(
                InboxEvent(
                    event_type="STATE_SYNC",
                    thrall_id="Thrall_New_99",
                    payload={"nearby_objects": "Bed (4m), Chair (6m), Campfire (8m)"},
                )
            )
            assert registry.get("Thrall_New_99").nearby_objects == [
                "Bed (4m)",
                "Chair (6m)",
                "Campfire (8m)",
            ]
            # Client submits reply back to server -> server broadcasts LOCAL_CHAT + USE_OBJECT + PLAY_EMOTE
            await engine.handle_event(
                InboxEvent(
                    event_type="CLIENT_KINDROID_REPLY",
                    thrall_id="Thrall_New_99",
                    payload={
                        "reply": '[CHAT: "Loud and clear, my key stays on your PC!"] [USE: Bed] [EMOTE: Sleep]'
                    },
                )
            )
            reply_cmds = await ipc_bridge.drain_outbox()
            assert any(
                c.command_type == "LOCAL_CHAT"
                and "Loud and clear" in c.payload["message"]
                for c in reply_cmds
            )
            assert any(
                c.command_type == "USE_OBJECT" and c.payload["object"] == "Bed"
                for c in reply_cmds
            )
            assert any(
                c.command_type == "PLAY_EMOTE" and c.payload["emote"] == "Sleep"
                for c in reply_cmds
            )
            from http_bridge import format_command_as_line
            use_cmd = next(c for c in reply_cmds if c.command_type == "USE_OBJECT")
            emote_cmd = next(c for c in reply_cmds if c.command_type == "PLAY_EMOTE")
            assert format_command_as_line(use_cmd) == "USE_OBJECT|Thrall_New_99|Bed"
            assert format_command_as_line(emote_cmd) == "PLAY_EMOTE|Thrall_New_99|Sleep"

            # Player closes game -> CLIENT_LOCAL Kin goes offline (zero heartbeats / prompts)
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CLIENT_OFFLINE",
                    payload={"owner_steam_id": "player_A"},
                )
            )
            assert not registry.get("Thrall_New_99").is_online
            fake_now[0] += 1200.0
            woken = engine.run_heartbeat_pass(now=fake_now[0])
            assert woken == [], f"Offline CLIENT_LOCAL Kin must not receive heartbeats, got {woken}"

            # Player logs back in -> Kin comes back online
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CLIENT_ONLINE",
                    payload={"owner_steam_id": "player_A"},
                )
            )
            assert registry.get("Thrall_New_99").is_online

            # Post-restart auto-rebind of a CLIENT_LOCAL Kin when owner is ALREADY online
            # (e.g. player logged in first, then their sector streamed in the thrall):
            # must preserve online status so PLAYER_CHAT is NOT silently dropped!
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="Thrall_StreamedIn_100",
                    payload={
                        "thrall_name": "Ashley the Bold",
                        "kin_id": "kin_ashley_01",
                        "owner_steam_id": "player_A",
                        "key_mode": "CLIENT_LOCAL",
                        "mode": "GUARD",
                        "current_pos": {"x": 1000.0, "y": 2000.0, "z": 50.0},
                        "nearby_players_count": 1,
                        "auto_rebind": True,
                    },
                )
            )
            assert len(registry) == 1
            rebound_online = registry.get("Thrall_StreamedIn_100")
            assert rebound_online is not None
            assert rebound_online.key_mode == KeyHostingMode.CLIENT_LOCAL
            assert rebound_online.is_online

            # Post-restart auto-rebind of a CLIENT_LOCAL Kin when owner is NOT online
            # (e.g. server booted before player logged in) must stay offline until owner joins.
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CLIENT_OFFLINE",
                    payload={"owner_steam_id": "player_A"},
                )
            )
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="Thrall_Restarted_101",
                    payload={
                        "thrall_name": "Ashley the Bold",
                        "kin_id": "kin_ashley_01",
                        "owner_steam_id": "player_A",
                        "key_mode": "CLIENT_LOCAL",
                        "mode": "GUARD",
                        "current_pos": {"x": 1000.0, "y": 2000.0, "z": 50.0},
                        "nearby_players_count": 1,
                        "auto_rebind": True,
                    },
                )
            )
            assert len(registry) == 1
            rebound_local = registry.get("Thrall_Restarted_101")
            assert rebound_local is not None
            assert rebound_local.key_mode == KeyHostingMode.CLIENT_LOCAL
            assert not rebound_local.is_online
            logger.info("PASS: Deduplication, live rename, local relative moves, auto-rebind, and CLIENT_LOCAL privacy mode verified.")
        finally:
            await kindroid.aclose()


async def test_devious_desires_addon() -> None:
    """Verify optional Kinthrall_DeviousDesires addon gating, all pose layers, and 2-actor scenes."""
    from http_bridge import format_command_as_line
    from parser import build_system_prompt

    with tempfile.TemporaryDirectory(prefix="conan_kin_dd_") as tmp:
        tmp_dir = Path(tmp)
        cfg = BridgeConfig(
            kindroid_api_key="kn_test_key",
            ipc_dir=tmp_dir,
            registry_path=tmp_dir / "kin_registry.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            kin_api_cooldown_sec=0.0,
        )
        registry = KinRegistry(cfg.registry_path)
        locations = LocationDirectory(cfg.locations_path)
        ipc = IPCBridge(cfg.ipc_dir)

        sent_prompts: list[str] = []
        reply_queue: list[str] = [
            '[CHAT: "Watch me dance!"] [POSE: Belly Dance] [ARMS: Hands On Hips] [FACE: Lustful]',
            '[CHAT: "Come here, darling."] [PARTNER_POSE: Cowgirl | Conan] [FACE: Ahegao]',
            '[CHAT: "Let me carry you!"] [PARTNER_POSE: Bridal Carry | Conan | swap]',
            '[CHAT: "Hold me close."] [PARTNER_POSE: Romantic Kiss]',
            '[CHAT: "On my knees for you."] [POSE: Ready To Please] [POSE: Stop]',
        ]

        def mock_reply(_kin_id: str, msg: str, _n: int) -> str:
            sent_prompts.append(msg)
            return reply_queue.pop(0) if reply_queue else '[CHAT: "Ready."]'

        kindroid = MockKindroidClient(mock_reply)
        engine = WorldEngine(cfg, registry, locations, kindroid, ipc)
        try:
            assert engine.dd_catalog.is_loaded
            assert not engine.dd_addon_active

            # Register a thrall BEFORE DD addon registers
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="Thrall_DD_1",
                    payload={
                        "thrall_name": "Nadia",
                        "kin_id": "kin_nadia_01",
                        "owner_steam_id": "player_dd",
                        "mode": "GUARD",
                        "current_pos": {"x": 100.0, "y": 200.0, "z": 50.0},
                        "nearby_players_count": 1,
                    },
                )
            )

            # Without ADDON_REGISTER, DD tags MUST NOT be in prompt and pose tags MUST NOT emit
            thrall = registry.get("Thrall_DD_1")
            assert thrall is not None
            prompt_no_dd = build_system_prompt(thrall, "Hi", location_label="Base", dd_addon_active=engine.dd_addon_active)
            assert "[POSE:" not in prompt_no_dd
            assert "[PARTNER_POSE:" not in prompt_no_dd
            cmds_ignored = await engine.apply_action_command(
                thrall,
                parse_action_response('[CHAT: "Hi"] [POSE: Belly Dance] [PARTNER_POSE: Hug | Conan]'),
            )
            assert all(c.command_type not in ("PLAY_POSE", "PLAY_PARTNER_POSE") for c in cmds_ignored)
            await ipc.drain_outbox()

            # Now simulate Kinthrall_DeviousDesires addon registering via ConanKindroidBridge
            await engine.handle_event(
                InboxEvent(
                    event_type="ADDON_REGISTER",
                    payload={"addon_id": "devious_desires", "version": "1.0.0"},
                )
            )
            assert engine.dd_addon_active

            # 1. Solo pose + arm pose + layered face (eyes + mouth)
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_DD_1",
                    payload={"player_name": "Conan", "message": "Dance for me"},
                )
            )
            await engine.drain_prompts()
            assert "[POSE:" in sent_prompts[-1]
            assert "[PARTNER_POSE:" in sent_prompts[-1]
            assert len(sent_prompts[-1]) < 3950
            out1 = await ipc.drain_outbox()
            pose_cmds = [c for c in out1 if c.command_type == "PLAY_POSE"]
            layers = {c.payload["layer"] for c in pose_cmds}
            assert {"POSE", "ARMS", "EYES", "MOUTH"}.issubset(layers), f"Unexpected layers: {layers}"
            for pc in pose_cmds:
                assert pc.payload["montage"].startswith("/Game/Mods/Devious_Desires/Anims/")
                line = format_command_as_line(pc)
                assert line.startswith(f"PLAY_POSE|Thrall_DD_1|{pc.payload['layer']}|/Game/Mods/Devious_Desires/Anims/")

            # 2. Explicit 2-actor partner scene (Cowgirl | Conan) + Ahegao face
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_DD_1",
                    payload={"player_name": "Conan", "message": "Come over here"},
                )
            )
            await engine.drain_prompts()
            out2 = await ipc.drain_outbox()
            p_cmds = [c for c in out2 if c.command_type == "PLAY_PARTNER_POSE"]
            assert len(p_cmds) == 1
            pc2 = p_cmds[0]
            assert pc2.payload["partner_name"] == "Conan"
            assert "_B_" in pc2.payload["thrall_montage"] or pc2.payload["thrall_montage"].endswith("_B_M") or "_B." in pc2.payload["thrall_montage"]
            assert "_A_" in pc2.payload["partner_montage"] or pc2.payload["partner_montage"].endswith("_A_M") or "_A." in pc2.payload["partner_montage"]
            line2 = format_command_as_line(pc2)
            assert line2.startswith("PLAY_PARTNER_POSE|Thrall_DD_1|Conan|/Game/Mods/Devious_Desires/Anims/")

            # 3. Swapped roles 2-actor scene (Bridal Carry | Conan | swap) -> Thrall gets _A_, Partner gets _B_
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_DD_1",
                    payload={"player_name": "Conan", "message": "Pick me up!"},
                )
            )
            await engine.drain_prompts()
            out3 = await ipc.drain_outbox()
            pc3 = [c for c in out3 if c.command_type == "PLAY_PARTNER_POSE"][0]
            assert "_A_" in pc3.payload["thrall_montage"]
            assert "_B_" in pc3.payload["partner_montage"]

            # 4. Partner scene without explicit partner -> defaults to last_chat_player_name ("Conan")
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_DD_1",
                    payload={"player_name": "Conan", "message": "Kiss me"},
                )
            )
            await engine.drain_prompts()
            out4 = await ipc.drain_outbox()
            pc4 = [c for c in out4 if c.command_type == "PLAY_PARTNER_POSE"][0]
            assert pc4.payload["partner_name"] == "Conan"

            # 5. Stop pose clears active_pose and emits STOP
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_DD_1",
                    payload={"player_name": "Conan", "message": "Stand up"},
                )
            )
            await engine.drain_prompts()
            out5 = await ipc.drain_outbox()
            stop_cmds = [c for c in out5 if c.command_type == "PLAY_POSE" and c.payload["layer"] == "STOP"]
            assert len(stop_cmds) == 1
            assert registry.get("Thrall_DD_1").active_pose == ""

            # 6. Kin-to-Kin 2-actor partner scene + feedback to partner Kin + POSE_EVENT PARTNER_LEFT
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="Thrall_DD_2",
                    payload={
                        "thrall_name": "Lydia",
                        "kin_id": "kin_lydia_02",
                        "owner_steam_id": "player_dd",
                        "mode": "GUARD",
                        "current_pos": {"x": 250.0, "y": 200.0, "z": 50.0},
                        "nearby_players_count": 1,
                    },
                )
            )
            reply_queue.extend(
                [
                    '[CHAT: "Come cuddle with me, Lydia."] [PARTNER_POSE: Cuddle | Lydia]',
                    '[CHAT: "Mmm, that feels nice."] [FACE: Happy]',
                    '[CHAT: "Oh, you left already?"]',
                ]
            )
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_DD_1",
                    payload={"player_name": "Conan", "message": "Cuddle with Lydia"},
                )
            )
            await engine.drain_prompts(max_cycles=10)
            # Lydia must have received a prompt mentioning the 2-actor Cuddle scene with Nadia
            assert any('2-actor scene "Cuddle 1" with you' in p for p in sent_prompts), (
                f"Expected Kin-to-Kin partner scene prompt for Lydia, got: {sent_prompts[-3:]}"
            )
            nadia = registry.get("Thrall_DD_1")
            lydia = registry.get("Thrall_DD_2")
            assert nadia is not None and lydia is not None
            assert nadia.active_partner_id == "Thrall_DD_2"
            assert lydia.active_partner_id == "Thrall_DD_1"
            assert "Cuddle" in lydia.active_pose

            # Simulate UE5 POSE_EVENT: PARTNER_LEFT -> clears both Kins and gives Nadia feedback prompt
            await ipc.drain_outbox()
            await engine.handle_event(
                InboxEvent(
                    event_type="POSE_EVENT",
                    thrall_id="Thrall_DD_1",
                    payload={"status": "PARTNER_LEFT", "label": "Cuddle", "partner_name": "Lydia"},
                )
            )
            assert nadia.active_pose == ""
            assert lydia.active_pose == ""
            await engine.drain_prompts(max_cycles=5)
            assert any("Lydia stepped away" in p for p in sent_prompts)

            # 7. [EQUIP_ON: Metal Collar | Lydia] -> with DD active, emits PLAY_POSE|EQUIP_ON (supports vanilla armor + DD/ACS accessories!)
            await ipc.drain_outbox()
            reply_queue.extend(
                [
                    '[CHAT: "Hold still, Lydia, let me fasten this collar on you."] [EQUIP_ON: Metal Collar | Lydia]',
                    '[CHAT: "Ooh, it clicked shut around my neck!"]',
                ]
            )
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_DD_1",
                    payload={"player_name": "Conan", "message": "Put the collar on Lydia"},
                )
            )
            await engine.drain_prompts(max_cycles=3)
            out_eq = await ipc.drain_outbox()
            eq_cmds = [c for c in out_eq if c.command_type == "PLAY_POSE" and c.payload.get("layer") == "EQUIP_ON"]
            assert len(eq_cmds) == 1
            assert format_command_as_line(eq_cmds[0]) == "PLAY_POSE|Thrall_DD_1|EQUIP_ON|Metal Collar|Lydia"

            # Simulate UE5 confirming EQUIP_ON_OK -> Lydia receives World Action notification
            await engine.handle_event(
                InboxEvent(
                    event_type="POSE_EVENT",
                    thrall_id="Thrall_DD_1",
                    payload={"status": "EQUIP_ON_OK", "label": "Metal Collar", "partner_name": "Lydia"},
                )
            )
            await engine.drain_prompts(max_cycles=3)
            assert any('took "Metal Collar" from their inventory' in p for p in sent_prompts)
            # Context-aware prompt suggestions should have triggered on "collar"
            assert any("Submission/BDSM poses:" in p for p in sent_prompts)

            # 7b. [UNDRESS] / [UNEQUIP: ...] / [DRESS] core WARDROBE commands (work with or without DD addon!)
            await ipc.drain_outbox()
            wardrobe_lines = []
            for raw_reply in (
                '[CHAT: "As you wish, taking off my armor."] [UNDRESS]',
                '[CHAT: "Slipping off my boots too."] [UNEQUIP: Boots]',
                '[CHAT: "Putting my clothes back on."] [DRESS]',
            ):
                act = parse_action_response(raw_reply)
                cmds = await engine.apply_action_command(nadia, act)
                for c in cmds:
                    if c.command_type == "WARDROBE":
                        wardrobe_lines.append(format_command_as_line(c))
            assert wardrobe_lines == [
                "WARDROBE|Thrall_DD_1|UNEQUIP|ALL",
                "WARDROBE|Thrall_DD_1|UNEQUIP|FEET",
                "WARDROBE|Thrall_DD_1|DRESS|ALL",
            ], f"Unexpected wardrobe commands: {wardrobe_lines}"

            # Also verify German / specific item / partner unequip + multi-tag & comma-list support
            p_de = parse_action_response('[CHAT: "Ziehe mein Oberteil aus."] [UNEQUIP: Oberteil]')
            assert p_de.unequip_item == "Oberteil"
            assert p_de.chat_text == "Ziehe mein Oberteil aus."
            assert engine._parse_unequip_arg("Oberteil", "Nadia") == ("CHEST", "SELF")
            assert engine._parse_unequip_arg("Metal Collar | Lydia", "Nadia") == ("Metal Collar", "Lydia")

            # Multi-tag [UNEQUIP: Head] [UNEQUIP: Chest] ... must emit ALL slots (not just the last one!)
            p_multi = parse_action_response(
                '[CHAT: "Taking off my whole armor."] '
                '[UNEQUIP: Head] [UNEQUIP: Chest] [UNEQUIP: Hands] [UNEQUIP: Legs] [UNEQUIP: Feet]'
            )
            multi_cmds = await engine.apply_action_command(nadia, p_multi)
            multi_lines = [format_command_as_line(c) for c in multi_cmds if c.command_type == "WARDROBE"]
            assert multi_lines == [
                "WARDROBE|Thrall_DD_1|UNEQUIP|HEAD",
                "WARDROBE|Thrall_DD_1|UNEQUIP|CHEST",
                "WARDROBE|Thrall_DD_1|UNEQUIP|HANDS",
                "WARDROBE|Thrall_DD_1|UNEQUIP|LEGS",
                "WARDROBE|Thrall_DD_1|UNEQUIP|FEET",
            ], f"Multi-tag unequip failed: {multi_lines}"

            # Comma-separated slot list [UNEQUIP: Head, Chest, Feet] must emit all slots for SELF
            p_csv = parse_action_response('[CHAT: "Armor off."] [UNEQUIP: Head, Chest, Feet]')
            csv_cmds = await engine.apply_action_command(nadia, p_csv)
            csv_lines = [format_command_as_line(c) for c in csv_cmds if c.command_type == "WARDROBE"]
            assert csv_lines == [
                "WARDROBE|Thrall_DD_1|UNEQUIP|HEAD",
                "WARDROBE|Thrall_DD_1|UNEQUIP|CHEST",
                "WARDROBE|Thrall_DD_1|UNEQUIP|FEET",
            ], f"Comma-list unequip failed: {csv_lines}"

            # [UNEQUIP: Head] + [UNDRESS] collapses to single UNEQUIP|ALL
            p_all_collapse = parse_action_response('[CHAT: "Everything off."] [UNEQUIP: Head] [UNDRESS]')
            col_cmds = await engine.apply_action_command(nadia, p_all_collapse)
            col_lines = [format_command_as_line(c) for c in col_cmds if c.command_type == "WARDROBE"]
            assert col_lines == ["WARDROBE|Thrall_DD_1|UNEQUIP|ALL"], f"Collapse failed: {col_lines}"

            # Multi-tag [DRESS]
            p_dress_multi = parse_action_response('[CHAT: "Dressing up."] [DRESS: Chest] [DRESS: Legs]')
            dm_cmds = await engine.apply_action_command(nadia, p_dress_multi)
            dm_lines = [format_command_as_line(c) for c in dm_cmds if c.command_type == "WARDROBE"]
            assert dm_lines == [
                "WARDROBE|Thrall_DD_1|DRESS|CHEST",
                "WARDROBE|Thrall_DD_1|DRESS|LEGS",
            ], f"Multi-tag dress failed: {dm_lines}"

            # Multi-tag & German [EQUIP_ON:] — with DD active -> PLAY_POSE|EQUIP_ON (handles armor + DD/ACS accessories on Player, Companion & Self!)
            p_eo_multi = parse_action_response(
                '[CHAT: "Putting these on."] '
                '[EQUIP_ON: Leather Collar an Silas] [EQUIP_ON: Iron Cuffs | Silas] '
                '[EQUIP_ON: Blindfold | Nadia] [EQUIP_ON: Champion\'s Helmet | Nadia]'
            )
            eo_cmds = await engine.apply_action_command(nadia, p_eo_multi)
            eo_all_lines = [format_command_as_line(c) for c in eo_cmds if c.command_type == "PLAY_POSE"]
            assert eo_all_lines == [
                "PLAY_POSE|Thrall_DD_1|EQUIP_ON|Leather Collar|Silas",
                "PLAY_POSE|Thrall_DD_1|EQUIP_ON|Iron Cuffs|Silas",
                "PLAY_POSE|Thrall_DD_1|EQUIP_ON|Blindfold|SELF",
                "PLAY_POSE|Thrall_DD_1|EQUIP_ON|Champion's Helmet|SELF",
            ], f"Multi-tag DD EQUIP_ON failed: {eo_all_lines}"

            # Also verify vanilla fallback (dd_addon_active=False) -> core WARDROBE|EQUIP_ON / WARDROBE|DRESS
            saved_addons = set(engine.active_addons)
            engine.active_addons.clear()
            try:
                assert not engine.dd_addon_active
                eo_van_cmds = await engine.apply_action_command(nadia, p_eo_multi)
                eo_van_lines = [format_command_as_line(c) for c in eo_van_cmds if c.command_type == "WARDROBE"]
                assert eo_van_lines == [
                    "WARDROBE|Thrall_DD_1|EQUIP_ON|Leather Collar|Silas",
                    "WARDROBE|Thrall_DD_1|EQUIP_ON|Iron Cuffs|Silas",
                    "WARDROBE|Thrall_DD_1|DRESS|Blindfold",
                    "WARDROBE|Thrall_DD_1|DRESS|Champion's Helmet",
                ], f"Vanilla EQUIP_ON fallback failed: {eo_van_lines}"
            finally:
                engine.active_addons.update(saved_addons)

            # Kin-to-Kin & Kin-to-Player undress/dress:
            # [UNEQUIP: Helmet | Lydia] / [UNDRESS: Lydia] -> dispatches WARDROBE directly to Lydia's thrall_id!
            # [UNEQUIP: Helmet | Conan] -> dispatches WARDROBE with PartnerName='Conan' to UE5!
            p_k2k_un = parse_action_response(
                '[CHAT: "Let me take your helmet off, Lydia."] [UNEQUIP: Helmet | Lydia] [UNDRESS: Conan]'
            )
            k2k_cmds = await engine.apply_action_command(nadia, p_k2k_un)
            k2k_lines = [format_command_as_line(c) for c in k2k_cmds if c.command_type == "WARDROBE"]
            assert k2k_lines == [
                "WARDROBE|Thrall_DD_2|UNEQUIP|HEAD",
                "WARDROBE|Thrall_DD_1|UNEQUIP|ALL|Conan",
            ], f"Partner UNEQUIP/UNDRESS failed: {k2k_lines}"

            p_k2k_all = parse_action_response('[CHAT: "Undressing Lydia."] [UNDRESS: Lydia] [DRESS: Lydia]')
            k2k_all_cmds = await engine.apply_action_command(nadia, p_k2k_all)
            k2k_all_lines = [format_command_as_line(c) for c in k2k_all_cmds if c.command_type == "WARDROBE"]
            assert k2k_all_lines == [
                "WARDROBE|Thrall_DD_2|UNEQUIP|ALL",
                "WARDROBE|Thrall_DD_2|DRESS|ALL",
            ], f"Shorthand [UNDRESS: Lydia] / [DRESS: Lydia] failed: {k2k_all_lines}"
            await engine.handle_event(
                InboxEvent(
                    event_type="POSE_EVENT",
                    thrall_id="Thrall_DD_1",
                    payload={"status": "UNEQUIP_FAILED", "label": "ALL", "partner_name": "SELF"},
                )
            )
            await engine.drain_prompts(max_cycles=2)
            assert any("tried to remove 'ALL' from yourself" in p for p in sent_prompts)

            # 8. Accurate official DD names & natural-language description matching
            cat = engine.dd_catalog
            assert cat.resolve_solo_pose("pray").name == "Religion - Praying On Knees"
            assert cat.resolve_solo_pose("sleep").name == "Sleep - On Back (Female)"
            assert cat.resolve_solo_pose("arms crossed").name == "Idle - Cross Arms (Female)"
            lute = cat.resolve_solo_pose("playing a lute")
            assert lute is not None and lute.name == "Play Lute" and "/AnimObj/" in lute.asset_path
            table_desc = cat.resolve_solo_pose("kneeling on all fours with flat back like a human table")
            assert table_desc is not None and table_desc.name == "Pose - Table"
            sed_desc = cat.resolve_solo_pose("lying gracefully on side propped on elbow")
            assert sed_desc is not None and sed_desc.name == "Lie On Ground - Seductive"
            chair_back = cat.resolve_solo_pose("straddling chair backwards")
            assert chair_back is not None and chair_back.name == "Sit On Chair - Chill Backward"
            chair_tied = cat.resolve_solo_pose("bound tightly to a chair")
            assert chair_tied is not None and chair_tied.name == "Sit On Chair - Tied"
            lap_p = cat.resolve_partner_scene("resting head in lap")
            assert lap_p is not None and lap_p.name == "Sitting - Lie Head On Lap"
            mating_p = cat.resolve_partner_scene("mating press")
            assert mating_p is not None and mating_p.name == "Missionary - Mating Press"
            smile_f = cat.resolve_face("smile")
            assert any(fm.layer == "MOUTH" and fm.name == "Happy Smile" for fm in smile_f)
            assert cat.resolve_solo_pose("xyzzy_nonexistent_pose_999") is None

            # 9. Verify active_addons persists across WorldEngine restart (e.g. after .env edit)
            engine_restarted = WorldEngine(cfg, registry, locations, kindroid, ipc)
            assert engine_restarted.dd_addon_active, "Expected devious_desires to persist across bridge restart"

            # 10. Prompt budget protection: large inventory + many benches + DD active + long chat
            # must NEVER truncate [END SYSTEM CONTEXT] or event_prompt!
            from models import ThrallRecord
            heavy_thrall = ThrallRecord(
                thrall_id="Thrall_Heavy",
                thrall_name="Ashley",
                kin_id="kin_ashley",
                inventory=[
                    "Champion's Helmet", "Champion's Chestguard", "Champion's Gauntlets",
                    "Champion's Leggings", "Champion's Boots", "Star Metal Great Sword",
                    "Infused Wraps", "Infused Wraps", "Pure Aloe Extract", "Pure Aloe Extract",
                ] + [f"Extra Relic {i}" for i in range(15)],
                nearby_objects=[
                    "Saddler's Worktable (15m)", "Torturer's Worktable (20m)",
                    "Improved Horticulturist's Bench (21m)", "Arcane Conflagurator (21m)",
                    "Arcane Caminus (20m)", "Precision Alchemist's Bench (19m)",
                    "Precision Firebowl Cauldron (20m)", "Improved Furnace (Kiln) (17m)",
                    "Garrison Armorer's Bench (18m)", "Plant-Based Tannery (14m)",
                    "Precision Tannery (21m)", "Improved Tanner's Table (15m)",
                ],
                nearby_players_count=1,
                last_chat_player_name="Daddy",
            )
            normal_ev = '[Local player Daddy says]: "Put the collar on Clara and kneel!"'
            normal_prompt = build_system_prompt(
                heavy_thrall,
                normal_ev,
                location_label="near Noob River (~235m away)",
                nearby_kins=["Clara"],
                known_locations=locations.names,
                dd_addon_active=True,
            )
            assert len(normal_prompt) <= 3950
            assert "Infused Wraps x2" in normal_prompt
            assert "[END SYSTEM CONTEXT]" in normal_prompt
            assert normal_prompt.endswith(normal_ev)

            huge_ev = '[Local player Daddy says]: "' + ("Keep holding that pose! " * 80) + 'END_MARKER"'
            huge_prompt = build_system_prompt(
                heavy_thrall,
                huge_ev,
                location_label="near Noob River (~235m away)",
                nearby_kins=["Clara"],
                known_locations=locations.names,
                dd_addon_active=True,
            )
            assert len(huge_prompt) <= 3950
            assert "[END SYSTEM CONTEXT]" in huge_prompt
            assert "END_MARKER" in huge_prompt

            # 8. Player-initiated Devious Desires partner animations (CHARNAME resolution, reverse catalog,
            #    bystander solo-pose filtering, menu-cycling debounce, and EXTERNAL_PARTNER_STOPPED)
            ext_bridal = engine.dd_catalog.resolve_external_partner_montages(
                "FTDD_cA_Bridal_B_M", "FTDD_cA_Bridal_A_M"
            )
            assert ext_bridal.is_partner_match and ext_bridal.matched_catalog
            assert ext_bridal.scene_name == "Carry - Bridal", ext_bridal
            assert ext_bridal.kin_role == "Actor B", ext_bridal

            ext_bystander = engine.dd_catalog.resolve_external_partner_montages(
                "FTDD_emote_sitting_chair_f_Montage", "FTDD_cA_Bridal_A_M"
            )
            assert not ext_bystander.is_partner_match, ext_bystander

            ext_3s = engine.dd_catalog.resolve_external_partner_montages(
                "FTDD_pA_3S_LiftedNelson_B_M", "FTDD_pA_3S_LiftedNelson_A_M"
            )
            assert ext_3s.is_partner_match
            assert "Lifted Nelson" in ext_3s.scene_name, ext_3s

            # Clear any prior queued prompts for Lydia and test fast menu-cycling debounce
            engine._pending_by_thrall.pop("Thrall_DD_2", None)
            engine._scheduled_thralls.discard("Thrall_DD_2")
            engine._external_pose_debounce_sec = 0.05

            # Player cycles through Bridal Carry -> Romantic Kiss within 50ms -> only Romantic Kiss notifies Lydia
            kiss_scene = engine.dd_catalog.resolve_partner_scene("Romantic Kiss")
            assert kiss_scene is not None
            kiss_b = kiss_scene.actor_b_path.rsplit(".", 1)[-1]
            kiss_a = kiss_scene.actor_a_path.rsplit(".", 1)[-1]

            engine._handle_pose_event(
                InboxEvent(
                    event_type="POSE_EVENT",
                    thrall_id="CHARNAME:Lydia",
                    payload={
                        "status": "EXTERNAL_PARTNER_STARTED",
                        "label": "FTDD_cA_Bridal_B_M|FTDD_cA_Bridal_A_M",
                        "partner_name": "Conan",
                    },
                ),
                now=200.0,
            )
            engine._handle_pose_event(
                InboxEvent(
                    event_type="POSE_EVENT",
                    thrall_id="CHARNAME:Lydia",
                    payload={
                        "status": "EXTERNAL_PARTNER_STARTED",
                        "label": f"{kiss_b}|{kiss_a}",
                        "partner_name": "Conan",
                    },
                ),
                now=200.02,
            )
            # Bystander Nadia sitting on chair should be ignored
            engine._pending_by_thrall.pop("Thrall_DD_1", None)
            engine._scheduled_thralls.discard("Thrall_DD_1")
            engine._handle_pose_event(
                InboxEvent(
                    event_type="POSE_EVENT",
                    thrall_id="CHARNAME:Nadia",
                    payload={
                        "status": "EXTERNAL_PARTNER_STARTED",
                        "label": "FTDD_emote_sitting_chair_f_Montage|FTDD_cA_Bridal_A_M",
                        "partner_name": "Conan",
                    },
                ),
                now=200.02,
            )
            await asyncio.sleep(0.10)
            lydia_jobs = engine._pending_by_thrall.get("Thrall_DD_2", [])
            assert len(lydia_jobs) == 1, f"Expected 1 debounced prompt for Lydia, got {lydia_jobs}"
            assert "Romantic Kiss" in lydia_jobs[0].prompt and "Conan" in lydia_jobs[0].prompt, lydia_jobs[0].prompt
            assert "Carry - Bridal" not in lydia_jobs[0].prompt
            assert "Romantic Kiss" in registry.get("Thrall_DD_2").active_pose
            assert not engine._pending_by_thrall.get("Thrall_DD_1"), "Bystander Nadia should not be notified"

            # Player ends the partner animation -> clears active_pose and notifies Lydia
            engine._handle_pose_event(
                InboxEvent(
                    event_type="POSE_EVENT",
                    thrall_id="CHARNAME:Lydia",
                    payload={
                        "status": "EXTERNAL_PARTNER_STOPPED",
                        "label": kiss_a,
                        "partner_name": "Conan",
                    },
                ),
                now=205.0,
            )
            assert registry.get("Thrall_DD_2").active_pose == ""
            lydia_jobs_after = engine._pending_by_thrall.get("Thrall_DD_2", [])
            assert len(lydia_jobs_after) == 2 and "ended the 'Romantic Kiss'" in lydia_jobs_after[-1].prompt

            logger.info("PASS: Optional Devious Desires addon gating, official names, semantic description matching, solo/arm/face layers, Kin-to-Kin & Player-initiated partner scenes, EQUIP_ON restraints, POSE_EVENT feedback, prompt budget protection, and restart persistence verified.")
        finally:
            await kindroid.aclose()


async def test_prompt_coalescing_name_routing_and_latency() -> None:
    """Verify per-Kin prompt coalescing, fresh state build, name-directed PLAYER_CHAT, and latency stats."""
    with tempfile.TemporaryDirectory(prefix="conan_bridge_coal_") as tmp_dir:
        tmp = Path(tmp_dir)
        cfg = BridgeConfig(
            kindroid_api_key="kn_test_key",
            ipc_dir=tmp / "ipc",
            registry_path=tmp / "kin_registry.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            log_dir=tmp / "logs",
            kin_chat_max_turns=2,
            kin_api_cooldown_sec=0.0,
            name_directed_chat=True,
        )
        registry = KinRegistry(cfg.registry_path)
        locations = LocationDirectory(cfg.locations_path)
        ipc = IPCBridge(cfg.ipc_dir)

        received: list[tuple[str, str]] = []

        def http_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            received.append((body["ai_id"], body["message"]))
            return httpx.Response(200, json={"reply": '[CHAT: "Understood."]'})

        kindroid = KindroidClient(
            api_key="kn_test_key",
            cooldown_sec=0.0,
            transport=httpx.MockTransport(http_handler),
        )
        engine = WorldEngine(cfg, registry, locations, kindroid, ipc)
        try:
            # Register Ashley and Clara right next to each other
            for tid, name, kid, x in (
                ("Thrall_Ashley", "Ashley", "kin_ashley", 1000.0),
                ("Thrall_Clara", "Clara", "kin_clara", 1100.0),
            ):
                await engine.handle_event(
                    InboxEvent(
                        event_type="KIN_REGISTER",
                        thrall_id=tid,
                        payload={
                            "thrall_name": name,
                            "kin_id": kid,
                            "pos": {"x": x, "y": 2000.0, "z": 0.0},
                            "nearby_players_count": 1,
                        },
                    )
                )

            # 1. Coalescing: 3 queued prompts (including a redundant heartbeat) merge into 1 chronological call
            engine.enqueue_prompt("Thrall_Ashley", "[Idle heartbeat]", source="heartbeat")
            engine.enqueue_prompt("Thrall_Ashley", '[World Event]: Pose stopped.', source="pose_feedback")
            engine.enqueue_prompt("Thrall_Ashley", '[Local player Daddy says]: "Test one"', source="player_chat")
            assert engine.pending_prompt_count() == 3

            # Mutate Ashley's state AFTER enqueueing to verify fresh system_block snapshot
            ashley = registry.get("Thrall_Ashley")
            assert ashley is not None
            ashley.equipped_weapon = "Star Metal Great Sword"

            await engine.drain_prompts(max_cycles=1)
            assert len(received) == 1
            kin_id, msg = received[0]
            assert kin_id == "kin_ashley"
            assert "[Idle heartbeat]" not in msg
            assert "[World Event]: Pose stopped." in msg
            assert 'Test one' in msg
            assert msg.index("Pose stopped.") < msg.index("Test one")
            assert "Weapon=Star Metal Great Sword" in msg

            # Drain Clara's kin_chat reaction and reset
            await engine.drain_prompts(max_cycles=10)
            received.clear()

            # 2. Latency summary must record real CallTiming for Ashley (and Clara)
            stats = engine.get_latency_summary()
            assert "Ashley" in stats
            assert stats["Ashley"]["calls"] >= 1
            assert stats["Ashley"]["last_api_sec"] >= 0.0
            assert stats["Ashley"]["last_reply_chars"] == len('[CHAT: "Understood."]')

            # 3. Name-directed PLAYER_CHAT (broadcast): "Ashley, hug Clara" -> only Ashley first!
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    payload={
                        "player_name": "Daddy",
                        "message": "Ashley, hug Clara",
                        "pos": {"x": 1050.0, "y": 2000.0, "z": 0.0},
                    },
                )
            )
            assert engine.pending_prompt_count() == 1
            assert "Thrall_Ashley" in engine._pending_by_thrall
            assert "Thrall_Clara" not in engine._pending_by_thrall
            engine._pending_by_thrall.clear()
            engine._scheduled_thralls.clear()
            while not engine._prompt_queue.empty():
                engine._prompt_queue.get_nowait()
                engine._prompt_queue.task_done()

            # 4. Name-directed PLAYER_CHAT (per-thrall explicit_id): Clara defers when message starts with "Ashley,"
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="Thrall_Clara",
                    payload={"player_name": "Daddy", "message": "Ashley, kneel down"},
                )
            )
            assert engine.pending_prompt_count() == 0

            # 5. Joint address ("Ashley and Clara, follow me") -> BOTH receive it!
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    payload={
                        "player_name": "Daddy",
                        "message": "Ashley and Clara, follow me",
                        "pos": {"x": 1050.0, "y": 2000.0, "z": 0.0},
                    },
                )
            )
            assert engine.pending_prompt_count() == 2

            # 6. Verify /health exposes latency_stats and pending_prompts
            http_bridge = LocalHTTPBridge(engine, ipc, host="127.0.0.1", port=0)
            await http_bridge.start()
            try:
                assert http_bridge._server is not None and http_bridge._server.sockets
                port = http_bridge._server.sockets[0].getsockname()[1]
                async with httpx.AsyncClient() as hc:
                    r = await hc.get(f"http://127.0.0.1:{port}/health")
                    assert r.status_code == 200
                    body = r.json()
                    assert body["pending_prompts"] == 2
                    assert "Ashley" in body["latency_stats"]
            finally:
                await http_bridge.stop()

            logger.info("PASS: Prompt coalescing, fresh state build, name-directed PLAYER_CHAT, and latency telemetry verified.")
        finally:
            await kindroid.aclose()


async def test_songweaver_addon() -> None:
    """Verify Kinthrall_Songweaver addon: multi-provider JSON, inventory gating, !sing broadcast & Kin [SING]."""
    from http_bridge import format_command_as_line
    from parser import build_system_prompt
    from songweaver import (
        SongweaverEngine,
        SpellEffect,
        extract_player_sing_query,
        get_caster_style,
    )

    # 1. Trigger & inventory detection helpers
    assert extract_player_sing_query("!sing Enter Sandman") == "Enter Sandman"
    assert extract_player_sing_query("/sing Ring of Fire") == "Ring of Fire"
    assert extract_player_sing_query("♪ Here Comes the Sun") == "Here Comes the Sun"
    assert extract_player_sing_query("Just talking normally") is None

    assert get_caster_style(["Iron Sword", "Songweaver's Lute"]) == "lute"
    assert get_caster_style(["Oat Tunic", "Resonance Stone"]) == "resonance"
    assert get_caster_style(["Iron Sword", "Torch"]) is None

    # 2. Hard safety bounds clamping
    wild = SpellEffect(
        effect_type="SPAWN_CRITTER",
        radius_m=999.0,
        magnitude=9999.0,
        target_filter="INVALID",
        vfx_key="BadVFX",
        sound_cue="BadSound",
        extra_param="DragonBoss",
    ).clamp_and_validate()
    assert wild.radius_m == 8.0
    assert wild.magnitude == 120.0
    assert wild.extra_param == "Goat"

    # 3. Parser [SING: ...] extraction and inventory-gated prompt injection
    parsed = parse_action_response('Watch this! [CHAT: "Hold onto your hats!"] [SING: "Thunderstruck"]')
    assert parsed.chat_text == "Hold onto your hats!"
    assert parsed.sing == "Thunderstruck"

    with tempfile.TemporaryDirectory(prefix="kinthrall_songweaver_") as tmp:
        tmp_path = Path(tmp)
        cfg = BridgeConfig(
            kindroid_api_key="kn_test_key",
            ipc_dir=tmp_path / "ipc",
            registry_path=tmp_path / "kin_registry.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            log_dir=tmp_path / "logs",
            kin_api_cooldown_sec=0.0,
            songweaver_player_cooldown_sec=0.0,
            songweaver_kin_cooldown_sec=60.0,
        )
        registry = KinRegistry(cfg.registry_path)
        locations = LocationDirectory(cfg.locations_path)
        ipc = IPCBridge(cfg.ipc_dir)

        gemini_calls: list[dict[str, Any]] = []

        def _gemini_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            gemini_calls.append(body)
            prompt_text = body["contents"][0]["parts"][0]["text"]
            if "recently repeated this exact song" in prompt_text:
                payload = {
                    "outcome_kind": "chaotic_backfire",
                    "narration": "The weave groans at hearing the same tune twice and drops a baffled goat beside Silas.",
                    "side_effect_note": "A bewildered goat blinks in violet smoke at Silas's boots.",
                    "effects": [
                        {
                            "effect_type": "SPAWN_CRITTER",
                            "radius_m": 4.0,
                            "magnitude": 90.0,
                            "target_filter": "CASTER",
                            "vfx_key": "SmokePuff",
                            "sound_cue": "LYRE_CHAOTIC",
                            "extra_param": "Goat",
                        }
                    ],
                }
            elif "Enter Sandman" in prompt_text:
                payload = {
                    "outcome_kind": "literal_twist",
                    "narration": "Silas's strings thrum a dark lullaby; nearby raiders slump snoring while silver dust swirls.",
                    "side_effect_note": "Drowsy silver dust makes everyone yawn and blinks out nearby torches.",
                    "effects": [
                        {
                            "effect_type": "SLEEP",
                            "radius_m": 15.0,
                            "magnitude": 85.0,
                            "target_filter": "HOSTILES",
                            "vfx_key": "FrostMist",
                            "sound_cue": "LYRE_MYSTIC",
                            "extra_param": "",
                        },
                        {
                            "effect_type": "BUFF",
                            "radius_m": 6.0,
                            "magnitude": 25.0,
                            "target_filter": "CASTER",
                            "vfx_key": "SmokePuff",
                            "sound_cue": "LYRE_CHAOTIC",
                            "extra_param": "Drunkenness",
                        },
                    ],
                }
            else:
                payload = {
                    "outcome_kind": "subtle_resonance",
                    "narration": "Lissa's quiet note wakes the iron latch and warms nearby wounds with soft gold light.",
                    "side_effect_note": "The hearth stones hum softly in tune with her voice.",
                    "effects": [
                        {
                            "effect_type": "HEAL",
                            "radius_m": 12.0,
                            "magnitude": 50.0,
                            "target_filter": "ALLIES",
                            "vfx_key": "GoldenGlow",
                            "sound_cue": "VOICE_RESONANCE",
                            "extra_param": "",
                        }
                    ],
                }
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]},
            )

        def _kin_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text='[CHAT: "By Crom, what did you just summon?"]')

        kindroid = KindroidClient(
            api_key=cfg.kindroid_api_key,
            cooldown_sec=0.0,
            transport=httpx.MockTransport(_kin_handler),
        )
        songweaver = SongweaverEngine(
            api_key="AIza_fake_test_key",
            model="gemini-2.5-flash",
            player_cooldown_sec=0.0,
            kin_cooldown_sec=60.0,
            transport=httpx.MockTransport(_gemini_handler),
        )
        engine = WorldEngine(
            config=cfg,
            registry=registry,
            locations=locations,
            kindroid=kindroid,
            ipc_bridge=ipc,
            songweaver=songweaver,
        )

        try:
            # Register 3 nearby Kins: Charlene (no lute), Ruby (Songweaver's Lute), Lissa (Resonance Stone)
            for tid, kid, name, inv in (
                ("T_Charlene", "kin_charlene", "Charlene", ["Mithril Blade", "Bow"]),
                ("T_Ruby", "kin_ruby", "Ruby", ["Iron Dagger", "Songweaver's Lute"]),
                ("T_Lissa", "kin_lissa", "Lissa", ["Oat Tunic", "Resonance Stone"]),
            ):
                await engine.handle_event(
                    InboxEvent(
                        event_type="KIN_REGISTER",
                        thrall_id=tid,
                        payload={
                            "kin_id": kid,
                            "thrall_name": name,
                            "pos": {"x": 1000.0, "y": 2000.0, "z": 0.0},
                            "inventory": inv,
                            "nearby_players_count": 1,
                        },
                    )
                )

            # Before ADDON_REGISTER, Songweaver is inactive
            assert not engine.songweaver_addon_active
            await engine.handle_event(
                InboxEvent(event_type="ADDON_REGISTER", payload={"addon_id": "songweaver"})
            )
            assert engine.songweaver_addon_active

            # Verify prompt gating: Charlene gets NO [SING], Ruby gets Lute [SING], Lissa gets Resonance [SING]
            charlene = registry.get("T_Charlene")
            ruby = registry.get("T_Ruby")
            lissa = registry.get("T_Lissa")
            assert charlene and ruby and lissa

            p_char = build_system_prompt(charlene, "Hello", location_label="Homestead", songweaver_addon_active=True)
            p_ruby = build_system_prompt(ruby, "Hello", location_label="Homestead", songweaver_addon_active=True)
            p_lissa = build_system_prompt(lissa, "Hello", location_label="Homestead", songweaver_addon_active=True)
            assert "[SING:" not in p_char
            assert "[SING:" in p_ruby and "Songweaver's Lute" in p_ruby
            assert "[SING:" in p_lissa and "Resonance Stone" in p_lissa

            # 4. Player !sing Enter Sandman (send duplicate mirror too — must dedup to 1 Gemini call!)
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="T_Charlene",
                    payload={
                        "player_name": "Silas",
                        "message": "!sing Enter Sandman",
                        "pos": {"x": 1000.0, "y": 2000.0, "z": 0.0},
                    },
                )
            )
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="T_Ruby",
                    payload={
                        "player_name": "Silas",
                        "message": "!sing Enter Sandman",
                        "pos": {"x": 1000.0, "y": 2000.0, "z": 0.0},
                    },
                )
            )
            assert len(gemini_calls) == 1
            # ALL 3 nearby connected Kins must be notified to react!
            assert engine.pending_prompt_count() == 3
            assert all(t in engine._pending_by_thrall for t in ("T_Charlene", "T_Ruby", "T_Lissa"))
            assert "[SPELLSONG EVENT]" in engine._pending_by_thrall["T_Charlene"][0].prompt

            # Verify outbox contains narration + 2 CAST_SPELL commands and formats cleanly as UE5 pipe lines
            cmds = await ipc.drain_outbox()
            cast_cmds = [c for c in cmds if c.command_type == "CAST_SPELL"]
            chat_cmds = [c for c in cmds if c.command_type == "LOCAL_CHAT"]
            assert len(chat_cmds) == 1 and chat_cmds[0].payload["thrall_name"] == "The Weave"
            assert len(cast_cmds) == 2
            assert cast_cmds[0].payload["effect_type"] == "SLEEP"
            assert cast_cmds[1].payload["effect_type"] == "BUFF"
            line0 = format_command_as_line(cast_cmds[0])
            assert line0.startswith("CAST_SPELL|T_Charlene|PLAYER|Silas|SLEEP|15.0|85.0|HOSTILES|FrostMist|LYRE_MYSTIC|NONE|")
            assert "||" not in line0 and len(line0.split("|")) == 17

            # Verify _extract_json_object tolerates trailing JSON / Extra data from OpenRouter free models
            from songweaver import _extract_json_object
            dup_json = json.dumps({"outcome_kind": "literal_twist", "narration": "Flame!", "effects": []}) + "\n" + json.dumps({"extra": True})
            assert _extract_json_object(dup_json)["outcome_kind"] == "literal_twist"

            # 5. Autonomous Kin casting:
            # Charlene (NO lute) tries [SING: "Fire"] -> ignored!
            await engine.apply_action_command(
                charlene,
                parse_action_response('[CHAT: "Testing."] [SING: "Ring of Fire"]'),
            )
            assert len(gemini_calls) == 1

            # Lissa (Resonance Stone) casts [SING: "Warm stone melody"] -> succeeds and notifies Charlene + Ruby!
            engine._pending_by_thrall.clear()
            engine._scheduled_thralls.clear()
            while not engine._prompt_queue.empty():
                engine._prompt_queue.get_nowait()
                engine._prompt_queue.task_done()
            await ipc.drain_outbox()

            await engine.apply_action_command(
                lissa,
                parse_action_response('[CHAT: "Listening."] [SING: "Warm stone melody"]'),
            )
            assert len(gemini_calls) == 2
            lissa_cmds = await ipc.drain_outbox()
            lissa_casts = [c for c in lissa_cmds if c.command_type == "CAST_SPELL"]
            assert len(lissa_casts) == 1 and lissa_casts[0].payload["effect_type"] == "HEAL"
            assert lissa_casts[0].payload["caster_type"] == "THRALL"
            # Nearby peers Charlene and Ruby notified of Lissa's spell!
            assert "T_Charlene" in engine._pending_by_thrall
            assert "T_Ruby" in engine._pending_by_thrall

            # 6. Repeat-song fatigue triggers chaotic backfire on second cast of "Enter Sandman"
            engine._recent_player_sings.clear()
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="T_Charlene",
                    payload={
                        "player_name": "Silas",
                        "message": "!sing Enter Sandman",
                        "pos": {"x": 1000.0, "y": 2000.0, "z": 0.0},
                    },
                )
            )
            assert len(gemini_calls) == 3
            repeat_cmds = [c for c in await ipc.drain_outbox() if c.command_type == "CAST_SPELL"]
            assert len(repeat_cmds) == 1
            assert repeat_cmds[0].payload["effect_type"] == "SPAWN_CRITTER"
            assert repeat_cmds[0].payload["extra_param"] == "Goat"

            # 7. Offline fallback works when no API key/provider is configured
            offline = SongweaverEngine(api_key="", player_cooldown_sec=0.0)
            try:
                fb = await offline.adjudicate_song(
                    caster_key="player:silas",
                    caster_name="Silas",
                    song_query="Thunderstruck",
                )
                assert fb.used_fallback is True
                assert fb.effects[0].effect_type == "LIGHTNING"
            finally:
                await offline.aclose()

            # 8. OpenAI-compatible provider (OpenRouter / Grok / Ollama) with ```json fences + SPAWN_ITEM + UNLOCK_DOOR + TELEPORT_PARTY
            def _openrouter_handler(request: httpx.Request) -> httpx.Response:
                assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
                req_text = request.content.decode("utf-8")
                if "Song / Melody: Ol' Man River" in req_text:
                    payload = {
                        "outcome_kind": "literal_twist",
                        "narration": "A deep river-chord folds the air, whisking Silas and his companions straight to Noob River.",
                        "side_effect_note": "Everyone lands ankle-deep in warm river sand with wet boots.",
                        "effects": [
                            {
                                "effect_type": "TELEPORT_PARTY",
                                "radius_m": 15.0,
                                "magnitude": 100.0,
                                "target_filter": "ALLIES",
                                "vfx_key": "GoldenGlow",
                                "sound_cue": "HARP_HEAL",
                                "extra_param": "Noob River",
                            }
                        ],
                    }
                else:
                    payload = {
                        "outcome_kind": "literal_twist",
                        "narration": "A scorching riff pops every lock nearby and drops a cold jug of ale in the dust.",
                        "side_effect_note": "Smoke rings drift across the hearth smelling of brimstone and hops.",
                        "effects": [
                            {
                                "effect_type": "UNLOCK_DOOR",
                                "radius_m": 14.0,
                                "magnitude": 60.0,
                                "target_filter": "NEARBY_DOORS",
                                "vfx_key": "GoldenGlow",
                                "sound_cue": "LYRE_CHAOTIC",
                                "extra_param": "",
                            },
                            {
                                "effect_type": "SPAWN_ITEM",
                                "radius_m": 4.0,
                                "magnitude": 2.0,
                                "target_filter": "CASTER",
                                "vfx_key": "SmokePuff",
                                "sound_cue": "LYRE_UPBEAT",
                                "extra_param": "Ale",
                            },
                        ],
                    }
                fenced = "Here you go!\n```json\n" + json.dumps(payload) + "\n```"
                return httpx.Response(200, json={"choices": [{"message": {"content": fenced}}]})

            or_eng = SongweaverEngine(
                provider="openrouter",
                api_key="sk-or-test-key",
                model="openrouter/free",
                player_cooldown_sec=0.0,
                transport=httpx.MockTransport(_openrouter_handler),
            )
            try:
                ol_res = await or_eng.adjudicate_song(
                    caster_key="player:silas",
                    caster_name="Silas",
                    song_query="Whiskey in the Jar",
                    known_locations=locations.names,
                )
                assert ol_res.used_fallback is False
                assert ol_res.effects[0].effect_type == "UNLOCK_DOOR"
                assert ol_res.effects[1].effect_type == "SPAWN_ITEM"
                assert ol_res.effects[1].extra_param == "Ale"
                assert ol_res.effects[1].magnitude == 2.0

                # Test end-to-end TELEPORT_PARTY ("Ol' Man River" -> Noob River) via WorldEngine
                engine.songweaver = or_eng
                engine._recent_player_sings.clear()
                await ipc.drain_outbox()
                await engine.handle_event(
                    InboxEvent(
                        event_type="PLAYER_CHAT",
                        thrall_id="T_Charlene",
                        payload={
                            "player_name": "Silas",
                            "message": "!sing Ol' Man River",
                            "pos": {"x": 1000.0, "y": 2000.0, "z": 0.0},
                        },
                    )
                )
                tp_cmds = [c for c in await ipc.drain_outbox() if c.command_type == "CAST_SPELL"]
                assert len(tp_cmds) == 1
                assert tp_cmds[0].payload["effect_type"] == "TELEPORT_PARTY"
                assert tp_cmds[0].payload["extra_param"] == "Noob River"
                assert tp_cmds[0].payload["dest_pos"]["x"] == 15200.0
                assert tp_cmds[0].payload["dest_pos"]["y"] == 236500.0
                # All nearby Kins' registry positions synced immediately to Noob River!
                assert charlene.current_pos.x == 15200.0
                assert ruby.current_pos.y == 236500.0
                assert lissa.current_pos.x == 15200.0
                tp_line = format_command_as_line(tp_cmds[0])
                assert tp_line.endswith("|15200.00|236500.00|-19850.00")
            finally:
                await or_eng.aclose()

            # 9. Vanilla Conan Sorcery spells + Dynamic songweaver_extra_spells.json + Security Allowlist
            from songweaver import VANILLA_SORCERY_SPELLS, load_extra_spells

            assert len(VANILLA_SORCERY_SPELLS) >= 20
            # Vanilla Sorcery: SlowFall (buff) & WallOfFire (actor) resolve to safe soft-path wire primitives
            e_sf = SpellEffect("SORCERY", 15.0, 999.0, "ALLIES", "Whirlwind", "HARP_HEAL", "SlowFall").clamp_and_validate()
            assert e_sf.effect_type == "APPLY_BUFF_PATH"
            assert e_sf.extra_param.endswith("/BP_Buff_Slow_Fall.BP_Buff_Slow_Fall_C")
            assert e_sf.magnitude <= 120.0

            e_wf = SpellEffect("SORCERY", 14.0, 999.0, "ALL", "FireBurst", "LYRE_CHAOTIC", "WallOfFire").clamp_and_validate()
            assert e_wf.effect_type == "SPAWN_ACTOR_PATH"
            assert e_wf.extra_param.endswith("/BP_ElementalWall_Lava_v2.BP_ElementalWall_Lava_v2_C")
            assert e_wf.magnitude <= 90.0

            # Toggle SONGWEAVER_ALLOW_SORCERY=false degrades SORCERY cleanly to VFX_ONLY
            e_off = SpellEffect("SORCERY", 14.0, 45.0, "ALL", "FireBurst", "LYRE_CHAOTIC", "WallOfFire").clamp_and_validate(allow_sorcery=False)
            assert e_off.effect_type == "VFX_ONLY" and e_off.extra_param == ""

            # Security: raw un-whitelisted APPLY_BUFF_PATH / SPAWN_ACTOR_PATH / SPAWN_ITEM_ID from AI MUST be rejected!
            for bad_eff in (
                SpellEffect("SPAWN_ACTOR_PATH", 10.0, 60.0, "ALL", "Sparks", "LYRE_MYSTIC", "/Game/Evil/Boss.Boss_C"),
                SpellEffect("APPLY_BUFF_PATH", 10.0, 60.0, "ALL", "Sparks", "LYRE_MYSTIC", "/Game/Evil/KillAll.KillAll_C"),
                SpellEffect("SPAWN_ITEM_ID", 6.0, 3.0, "CASTER", "SmokePuff", "LYRE_MYSTIC", "999999"),
            ):
                clamped = bad_eff.clamp_and_validate()
                assert clamped.effect_type == "VFX_ONLY" and clamped.extra_param == ""

            # Load custom songweaver_extra_spells.json (enabled vs disabled vs unsafe path)
            extra_json = tmp_path / "songweaver_extra_spells.json"
            extra_json.write_text(
                json.dumps(
                    {
                        "spells": [
                            {
                                "id": "mod_flight",
                                "name": "Arcane Flight",
                                "mod": "ShimasCompendium",
                                "description": "Grants magical flight",
                                "kind": "APPLY_BUFF_PATH",
                                "asset_path": "/Game/Mods/ShimasCompendium/Systems/Buffs/BP_AC_Flight_T1.BP_AC_Flight_T1_C",
                                "target_filter": "ALLIES",
                                "radius_m": 12.0,
                                "magnitude": 30.0,
                                "vfx_key": "/Game/Mods/ShimasCompendium/FX/P_Flight.P_Flight",
                                "sound_cue": "LYRE_MYSTIC",
                                "enabled": True,
                            },
                            {
                                "id": "mod_scroll",
                                "name": "Scroll of Starfire",
                                "mod": "ArcaneMod",
                                "description": "Conjures a Starfire Scroll",
                                "kind": "SPAWN_ITEM_ID",
                                "asset_path": "912345",
                                "target_filter": "CASTER",
                                "radius_m": 5.0,
                                "magnitude": 2.0,
                                "vfx_key": "FireBurst",
                                "sound_cue": "LYRE_CHAOTIC",
                                "enabled": True,
                            },
                            {
                                "id": "disabled_spell",
                                "kind": "SPAWN_ITEM_ID",
                                "asset_path": "912346",
                                "enabled": False,
                            },
                            {
                                "id": "unsafe_path_spell",
                                "kind": "SPAWN_ACTOR_PATH",
                                "asset_path": "/Game/Bad|Inject/../../Hack",
                                "enabled": True,
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            loaded_extra = load_extra_spells(extra_json)
            assert set(loaded_extra.keys()) == {"mod_flight", "mod_scroll"}

            def _mod_spell_handler(request: httpx.Request) -> httpx.Response:
                req_text = request.content.decode("utf-8")
                assert "MOD_SPELL:" in req_text and "mod_flight" in req_text
                assert "SORCERY:" in req_text and "SlowFall" in req_text
                payload = {
                    "outcome_kind": "true",
                    "narration": "Wings of shimmering wind lift the party while a scroll of starfire drops from a spark.",
                    "side_effect_note": "Feathers of blue static drift upward off everyone's shoulders.",
                    "effects": [
                        {
                            "effect_type": "MOD_SPELL",
                            "radius_m": 12.0,
                            "magnitude": 30.0,
                            "target_filter": "ALLIES",
                            "vfx_key": "Whirlwind",
                            "sound_cue": "LYRE_MYSTIC",
                            "extra_param": "mod_flight",
                        },
                        {
                            "effect_type": "MOD_SPELL",
                            "radius_m": 5.0,
                            "magnitude": 2.0,
                            "target_filter": "CASTER",
                            "vfx_key": "FireBurst",
                            "sound_cue": "LYRE_CHAOTIC",
                            "extra_param": "mod_scroll",
                        },
                        {
                            "effect_type": "SORCERY",
                            "radius_m": 15.0,
                            "magnitude": 45.0,
                            "target_filter": "ALLIES",
                            "vfx_key": "DarkChoir",
                            "sound_cue": "GHOST_CHOIR",
                            "extra_param": "CreepingDarkness",
                        },
                    ],
                }
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

            mod_eng = SongweaverEngine(
                provider="openrouter",
                api_key="sk-or-test-key",
                model="openrouter/free",
                player_cooldown_sec=0.0,
                extra_spells_path=extra_json,
                transport=httpx.MockTransport(_mod_spell_handler),
            )
            try:
                ms_res = await mod_eng.adjudicate_song(
                    caster_key="player:silas",
                    caster_name="Silas",
                    song_query="Learning to Fly",
                )
                assert len(ms_res.effects) == 3
                assert ms_res.effects[0].effect_type == "APPLY_BUFF_PATH"
                assert ms_res.effects[0].extra_param == "/Game/Mods/ShimasCompendium/Systems/Buffs/BP_AC_Flight_T1.BP_AC_Flight_T1_C"
                assert ms_res.effects[0].vfx_key == "/Game/Mods/ShimasCompendium/FX/P_Flight.P_Flight"
                assert ms_res.effects[1].effect_type == "SPAWN_ITEM_ID"
                assert ms_res.effects[1].extra_param == "912345"
                assert ms_res.effects[1].magnitude == 2.0
                assert ms_res.effects[2].effect_type == "SPAWN_ACTOR_PATH"
                assert ms_res.effects[2].extra_param.endswith("/BP_Spell_Darkness_Dome.BP_Spell_Darkness_Dome_C")
                # Verify 17-field UE5 pipe serialization stays intact with soft paths!
                from models import OutboxCommand

                cmd_ms = OutboxCommand(
                    command_type="CAST_SPELL",
                    thrall_id="T_Charlene",
                    payload={
                        "caster_type": "PLAYER",
                        "caster_name": "Silas",
                        "effect_type": ms_res.effects[0].effect_type,
                        "radius_m": ms_res.effects[0].radius_m,
                        "magnitude": ms_res.effects[0].magnitude,
                        "target_filter": ms_res.effects[0].target_filter,
                        "vfx_key": ms_res.effects[0].vfx_key,
                        "sound_cue": ms_res.effects[0].sound_cue,
                        "extra_param": ms_res.effects[0].extra_param,
                        "pos": {"x": 1000.0, "y": 2000.0, "z": 0.0},
                        "dest_pos": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                )
                ms_line = format_command_as_line(cmd_ms)
                assert len(ms_line.split("|")) == 17 and "||" not in ms_line
            finally:
                await mod_eng.aclose()

            # Offline fallback also maps Sorcery songs when allow_sorcery=True
            fb_sorc_eng = SongweaverEngine(api_key="", player_cooldown_sec=0.0, allow_sorcery=True)
            try:
                fb_fly = await fb_sorc_eng.adjudicate_song(
                    caster_key="player:silas",
                    caster_name="Silas",
                    song_query="Free Fallin'",
                )
                assert fb_fly.effects[0].effect_type == "APPLY_BUFF_PATH"
                assert fb_fly.effects[0].extra_param.endswith("/BP_Buff_Slow_Fall.BP_Buff_Slow_Fall_C")
            finally:
                await fb_sorc_eng.aclose()

            logger.info("PASS: Songweaver addon (OpenRouter + Gemini, Sorcery + Dynamic Mod Spells + Security Allowlist, SPAWN_ITEM, UNLOCK_DOOR, TELEPORT_PARTY, inventory gating, !sing broadcast, Kin [SING], repeat fatigue, fallback) verified.")
        finally:
            await songweaver.aclose()
            await kindroid.aclose()


async def test_v040_features() -> None:
    """Verify v0.4.0: inventory slots, native gathering with tool gating, real workstation crafting,
    walk-to-furniture pose snapping (chairs, beds, bondage devices), and compact context-gated prompts."""
    from crafting_catalog import ConanCraftingCatalog, infer_furniture_query_for_pose
    from http_bridge import format_command_as_line
    from parser import build_system_prompt

    cat = ConanCraftingCatalog()
    iron_bar = cat.resolve_recipe("Iron Bar")
    assert iron_bar is not None and iron_bar.recipe_id == 11501 and iron_bar.station_hint == "Furnace"
    gruel = cat.resolve_recipe("Gruel")
    assert gruel is not None and gruel.recipe_id == 13540 and gruel.station_hint == "Campfire"
    ironstone = cat.resolve_item_template_id("Ironstone")
    assert ironstone is not None and ironstone[0] == 11001

    # Verify smart furniture inference for chairs, beds, bondage devices, and ground-pose preservation
    assert infer_furniture_query_for_pose("Sit On Chair - Relaxed", "Let me sit.", ["Wooden Chair (3m)"]) == "SEAT"
    assert infer_furniture_query_for_pose("Sit On Chair - Throne (Female)", "Taking the throne.", ["Stone Throne (4m)"]) == "Throne"
    assert infer_furniture_query_for_pose("Sit On Ground", "Sitting on the floor.", ["Wooden Chair (3m)"]) is None
    assert infer_furniture_query_for_pose("Sit", "I sit in the sand.", ["Wooden Chair (3m)"], is_emote=True) is None
    assert infer_furniture_query_for_pose("Sit", "Having a seat.", ["Wooden Chair (3m)"], is_emote=True) == "SEAT"
    assert infer_furniture_query_for_pose("Lie On Bed", "Time to rest.", ["Fiber Bed (5m)"]) == "BED"
    assert infer_furniture_query_for_pose("Bound - Pillory", "Lock me in.", ["Wooden Pillory (4m)"]) == "Pillory"
    assert infer_furniture_query_for_pose("Restraint - Tied", "Ready.", ["Torture Cross (4m)"]) == "BONDAGE"

    # Verify new tag parsing
    p1 = parse_action_response('[CHAT: "On it!"] [GATHER: Iron] [CRAFT: Iron Bar, 10] [STORE: Ironstone, Furnace, 50] [TAKE: Iron Bar, Furnace]')
    assert p1.gather == "Iron"
    assert p1.craft == ("Iron Bar", 10, "")
    assert p1.store == ("Ironstone", "Furnace", 50)
    assert p1.take == ("Iron Bar", "Furnace", 0)

    with tempfile.TemporaryDirectory(prefix="kinthrall_v040_") as tmp:
        tmp_path = Path(tmp)
        cfg = BridgeConfig(
            kindroid_api_key="test_key",
            ipc_dir=tmp_path / "ipc",
            registry_path=tmp_path / "kin_registry.json",
            key_vault_path=tmp_path / "keys.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            log_dir=tmp_path / "logs",
            thrall_inventory_slots=24,
            allow_thrall_gathering=True,
            allow_thrall_crafting=True,
            allow_furniture_pose_snap=True,
            enabled_addons=("devious_desires",),
        )
        ipc = IPCBridge(cfg.ipc_dir)
        registry = KinRegistry(cfg.registry_path)
        locations = LocationDirectory(cfg.locations_path)
        kindroid = KindroidClient(api_key="test_key", api_url=cfg.kindroid_api_url)
        engine = WorldEngine(cfg, registry, locations, kindroid, ipc)

        try:
            # 1. Register Kin -> automatically emits SET_INVENTORY_SLOTS=24
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="T_Clara",
                    payload={
                        "thrall_name": "Clara",
                        "kin_id": "kin_clara",
                        "pos": {"x": 1000.0, "y": 2000.0, "z": 0.0},
                        "inventory": ["Iron Pick", "Ironstone", "Plant Fiber"],
                        "nearby_objects": ["Furnace (3m)", "Wooden Chair (2m)", "Wooden Pillory (4m)"],
                        "nearby_players_count": 1,
                    },
                )
            )
            reg_cmds = await ipc.drain_outbox()
            slot_cmds = [c for c in reg_cmds if c.command_type == "SET_INVENTORY_SLOTS"]
            assert len(slot_cmds) == 1 and slot_cmds[0].payload["slots"] == 24
            slot_line = format_command_as_line(slot_cmds[0])
            assert slot_line == "SET_INVENTORY_SLOTS|T_Clara|24"

            clara = registry.get("T_Clara")
            assert clara is not None

            # 2. Context-gated prompt compaction check:
            # Clara has Iron Pick + Furnace nearby -> sees [GATHER:] and [CRAFT:], stays compact!
            prompt_with = build_system_prompt(
                clara,
                "Player says: hello",
                location_label="Home",
                dd_addon_active=True,
                allow_gathering=True,
                allow_crafting=True,
            )
            assert "[GATHER:" in prompt_with and "[CRAFT:" in prompt_with
            assert len(prompt_with) < 2800

            # Without tools or stations -> neither [GATHER:] nor [CRAFT:] clutters the prompt!
            bare = clara.model_copy(update={"inventory": ["Bread"], "equipped_weapon": "Sword", "nearby_objects": ["Wooden Chair (2m)"]})
            prompt_bare = build_system_prompt(
                bare,
                "Player says: how are you?",
                location_label="Home",
                dd_addon_active=False,
                allow_gathering=True,
                allow_crafting=True,
            )
            assert "[GATHER:" not in prompt_bare and "[CRAFT:" not in prompt_bare
            assert len(prompt_bare) < 1400

            # 3. Gathering tool gating: Clara has Iron Pick -> Iron succeeds, Wood (no Hatchet, wait Pickaxe? Iron Pick has 'pick' not 'pickaxe'!)
            await engine.apply_action_command(clara, parse_action_response('[CHAT: "Mining iron!"] [GATHER: Iron]'))
            g_cmds = [c for c in await ipc.drain_outbox() if c.command_type == "GATHER_RESOURCE"]
            assert len(g_cmds) == 1
            assert g_cmds[0].payload["category"] == "IRON"
            assert g_cmds[0].payload["tool_name"] == "Iron Pick"
            g_line = format_command_as_line(g_cmds[0])
            assert g_line == "GATHER_RESOURCE|T_Clara|IRON|Iron Pick" and "||" not in g_line

            # Bare thrall without pick -> [GATHER: Iron] is ignored!
            clara.inventory = ["Bread"]
            await engine.apply_action_command(clara, parse_action_response('[CHAT: "Trying!"] [GATHER: Iron]'))
            assert not [c for c in await ipc.drain_outbox() if c.command_type == "GATHER_RESOURCE"]

            # 4. Real crafting & transfers
            await engine.apply_action_command(
                clara,
                parse_action_response('[CHAT: "Smelting!"] [STORE: Ironstone, Furnace, 40] [CRAFT: Iron Bar, 10]'),
            )
            out_c = await ipc.drain_outbox()
            trf = [c for c in out_c if c.command_type == "TRANSFER_ITEM"]
            crf = [c for c in out_c if c.command_type == "CRAFT_ITEM"]
            assert len(trf) == 1 and format_command_as_line(trf[0]).startswith("TRANSFER_ITEM|T_Clara|STORE|Furnace")
            assert format_command_as_line(trf[0]).endswith("|11001|40")
            assert len(crf) == 1
            crf_line = format_command_as_line(crf[0])
            assert crf_line.startswith("CRAFT_ITEM|T_Clara|Furnace") and crf_line.endswith("|11501|10|11001:2|Iron Bar")

            # Verify Gruel sends Campfire;Bonfire;Grill;... multi-keyword spec (even without Grill in nearby_objects!)
            await engine.apply_action_command(clara, parse_action_response('[CHAT: "Cooking gruel!"] [CRAFT: Gruel, 2]'))
            gruel_crf = [c for c in await ipc.drain_outbox() if c.command_type == "CRAFT_ITEM"]
            assert len(gruel_crf) == 1
            g_spec = gruel_crf[0].payload["station_query"]
            assert "Campfire" in g_spec and "Grill" in g_spec and "Stove" not in g_spec
            assert gruel_crf[0].payload["recipe_id"] == 13540
            assert gruel_crf[0].payload["ingredients_csv"] == "12001:5,13015:1"

            # Verify [TAKE: Gruel, Grill] NEVER leaks Stove/Improved Stove into station_query!
            saved_objs = list(clara.nearby_objects)
            clara.nearby_objects = ["Improved Stove (1m)", "Grill (3m: Gruel x5)"]
            await engine.apply_action_command(clara, parse_action_response('[CHAT: "Taking gruel!"] [TAKE: Gruel, Grill]'))
            take_grill = [c for c in await ipc.drain_outbox() if c.command_type == "TRANSFER_ITEM"]
            assert len(take_grill) == 1
            assert take_grill[0].payload["station_query"] == "Grill", take_grill[0].payload
            assert take_grill[0].payload["item_template_id"] == 13540
            # Even when Grill is NOT in nearby_objects, Grill aliases never include Stove!
            clara.nearby_objects = ["Improved Stove (1m)"]
            await engine.apply_action_command(clara, parse_action_response('[CHAT: "Taking gruel!"] [TAKE: Gruel, Grill]'))
            take_grill2 = [c for c in await ipc.drain_outbox() if c.command_type == "TRANSFER_ITEM"]
            assert len(take_grill2) == 1
            assert "Grill" in take_grill2[0].payload["station_query"]
            assert "Stove" not in take_grill2[0].payload["station_query"]
            # Verify CraftableNow fridge/container recipe discovery & Fridge/Kühlschrank alias!
            fridge_objs = [
                "Improved Preservation Box (2m: Gruel x5; Egg x12; Spice x20; Honey x51; Seeds x10; Plant Fiber x40)",
                "Improved Stove (1m: Wood x160)",
                "Grill (3m: Wood x50)",
            ]
            sugg = engine.crafting_catalog.build_recipe_hint_for_chat(
                "Clara, schau in den Fridge und such dir selbst ein Rezept aus, das du kochen kannst!",
                inventory=["Leavening Agent x4"],
                nearby_objects=fridge_objs,
            )
            assert "CraftableNow" in sugg, sugg
            assert "Enhanced Gruel" in sugg, sugg
            assert "Honeyed Eggs" in sugg, sugg
            assert "Gruel (@ Campfire" in sugg, sugg
            # Normal smalltalk produces zero recipe bloat
            assert engine.crafting_catalog.build_recipe_hint_for_chat(
                "Wie geht es dir heute?",
                inventory=["Leavening Agent x4"],
                nearby_objects=fridge_objs,
            ) == ""
            # Fridge / Kühlschrank alias resolves directly to Improved Preservation Box!
            clara.nearby_objects = fridge_objs
            await engine.apply_action_command(clara, parse_action_response('[CHAT: "Hole Eier!"] [TAKE: Egg, Fridge]'))
            take_fridge = [c for c in await ipc.drain_outbox() if c.command_type == "TRANSFER_ITEM"]
            assert len(take_fridge) == 1 and take_fridge[0].payload["station_query"] == "Improved Preservation Box"
            clara.nearby_objects = saved_objs

            # 5. Walk-to-furniture DD pose snapping (Chair -> PLAY_POSE_AT, Ground -> PLAY_POSE)
            await engine.apply_action_command(clara, parse_action_response('[CHAT: "Sitting down."] [POSE: Sit Chair Relaxed]'))
            p_cmds = await ipc.drain_outbox()
            at_cmds = [c for c in p_cmds if c.command_type == "PLAY_POSE_AT"]
            assert len(at_cmds) == 1 and at_cmds[0].payload["furniture_query"] == "SEAT"
            at_line = format_command_as_line(at_cmds[0])
            assert at_line.startswith("PLAY_POSE_AT|T_Clara|SEAT|POSE|") and "||" not in at_line

            # Ground pose stays PLAY_POSE (does not snap onto chair!)
            await engine.apply_action_command(clara, parse_action_response('[CHAT: "On the floor."] [POSE: Sit Ground]'))
            p_cmds2 = await ipc.drain_outbox()
            assert any(c.command_type == "PLAY_POSE" for c in p_cmds2)
            assert not any(c.command_type == "PLAY_POSE_AT" for c in p_cmds2)

            logger.info("PASS: v0.4.0 features (inventory slots, native gathering tool gating, real workstation crafting/transfers, walk-to-furniture pose snapping, compact context-gated prompts) verified.")
        finally:
            await kindroid.aclose()


async def test_personal_landmarks_and_task_callbacks() -> None:
    """Verify per-player landmarks (!landmark, [MARK:], isolation, persistence) & TASK_EVENT."""
    logger.info("Running per-player landmarks & TASK_EVENT callback verification...")
    with tempfile.TemporaryDirectory(prefix="conan_landmarks_") as tmp:
        tmp_dir = Path(tmp)
        project_root = Path(__file__).resolve().parent
        pl_path = tmp_dir / "player_landmarks.json"

        config = BridgeConfig(
            kindroid_api_key="kn_test_landmarks",
            ipc_dir=tmp_dir / "ipc",
            registry_path=tmp_dir / "kin_registry.json",
            locations_path=project_root / "locations.json",
            player_landmarks_path=pl_path,
            log_dir=tmp_dir / "logs",
            http_bridge_enabled=False,
            allow_autonomous_task_callbacks=True,
            task_callback_cooldown_sec=0.0,
        )
        locations = LocationDirectory(
            config.locations_path, player_landmarks_path=config.player_landmarks_path
        )
        registry = KinRegistry(config.registry_path)
        ipc = IPCBridge(config.ipc_dir)
        kindroid = KindroidClient(
            api_key=config.kindroid_api_key,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
        )
        engine = WorldEngine(config, registry, locations, kindroid, ipc)
        try:
            # Register two Kins owned by two DIFFERENT players on a dedicated server
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="T_PlayerA",
                    payload={
                        "thrall_name": "Clara",
                        "kin_id": "kin_clara",
                        "owner_steam_id": "SteamPlayerA",
                        "pos": {"x": 27019.0, "y": 219936.0, "z": -20056.0},
                        "inventory": ["Star Metal Pickaxe"],
                    },
                )
            )
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="T_PlayerB",
                    payload={
                        "thrall_name": "Bjorn",
                        "kin_id": "kin_bjorn",
                        "owner_steam_id": "SteamPlayerB",
                        "pos": {"x": -10000.0, "y": 50000.0, "z": -15000.0},
                    },
                )
            )
            await ipc.drain_outbox()

            # 1. Player A types "!landmark Iron Mine" in Local Chat (instant, 0 API calls!)
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="T_PlayerA",
                    payload={"player_name": "Alice", "message": "!landmark Iron Mine"},
                )
            )
            # Duplicate mirror within 3s must be deduplicated cleanly
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="T_PlayerA",
                    payload={"player_name": "Alice", "message": "!landmark Iron Mine"},
                )
            )
            out1 = await ipc.drain_outbox()
            assert len(out1) == 1 and out1[0].command_type == "LOCAL_CHAT"
            assert "Saved landmark 'Iron Mine'" in out1[0].payload["message"]
            assert engine._prompt_queue.empty(), "!landmark must NOT call Kindroid API"

            # Verify isolation & prompt priority
            assert locations.names_for("SteamPlayerA")[0] == "Iron Mine"
            assert "Iron Mine" not in locations.names_for("SteamPlayerB")
            assert locations.describe_position(
                Position(x=27019.0, y=219936.0, z=-20056.0), owner_id="SteamPlayerA"
            ) == "at Iron Mine"
            assert locations.resolve("Iron Mine", owner_id="SteamPlayerA") is not None
            assert locations.resolve("Iron Mine", owner_id="SteamPlayerB") is None

            # Verify persistence across bridge restarts
            reloaded = LocationDirectory(
                config.locations_path, player_landmarks_path=config.player_landmarks_path
            )
            assert reloaded.resolve("iron mine", owner_id="SteamPlayerA") is not None

            # 2. Natural roleplay [MARK: Base] & [UNMARK: Base]
            from parser import build_system_prompt
            clara = registry.get("T_PlayerA")
            assert clara is not None
            mark_prompt = build_system_prompt(
                clara,
                '[Local player Alice says]: "Clara, merk dir diesen Ort als Base"',
                location_label="at Iron Mine",
                known_locations=locations.names_for("SteamPlayerA"),
            )
            assert "[MARK: PlaceName]" in mark_prompt
            assert "Landmarks: Iron Mine," in mark_prompt

            clara.current_pos = Position(x=25000.0, y=215000.0, z=-19900.0)
            parsed_mark = parse_action_response('[CHAT: "Merke ich mir!"] [MARK: Base]')
            assert parsed_mark.mark_location == "Base"
            await engine.apply_action_command(clara, parsed_mark)
            await ipc.drain_outbox()
            assert locations.names_for("SteamPlayerA")[:2] == ["Base", "Iron Mine"]

            # 3. Chained [MOVE: Iron Mine] + [GATHER: Iron] -> ARRIVED triggers immediate GATHER_RESOURCE!
            clara.nearby_players_count = 1
            await engine.apply_action_command(
                clara,
                parse_action_response('[CHAT: "Heading to the Iron Mine!"] [MOVE: Iron Mine] [GATHER: Iron]'),
            )
            move_cmds = await ipc.drain_outbox()
            assert any(
                c.command_type == "MOVE_TO" and c.payload.get("location_name") == "Iron Mine"
                for c in move_cmds
            )
            assert not any(c.command_type == "GATHER_RESOURCE" for c in move_cmds)

            await engine.handle_event(
                InboxEvent(
                    event_type="TASK_EVENT",
                    thrall_id="T_PlayerA",
                    payload={"reason": "ARRIVED", "detail": ""},
                )
            )
            arr_cmds = await ipc.drain_outbox()
            assert any(
                c.command_type == "GATHER_RESOURCE" and c.payload.get("category") == "IRON"
                for c in arr_cmds
            )

            # 4. GATHER_COMPLETE enqueues an autonomous prompt cleanly (no TypeError!)
            await engine.handle_event(
                InboxEvent(
                    event_type="TASK_EVENT",
                    thrall_id="T_PlayerA",
                    payload={"reason": "GATHER_COMPLETE", "detail": "IRON"},
                )
            )
            assert not engine._prompt_queue.empty()
            queued_jobs = engine._pending_by_thrall.get("T_PlayerA", [])
            assert queued_jobs and queued_jobs[-1].source == "task_gather_complete"

            # 5. !landmarks list & !dellandmark delete
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="T_PlayerA",
                    payload={"player_name": "Alice", "message": "!landmarks"},
                )
            )
            out_list = await ipc.drain_outbox()
            assert len(out_list) == 1 and "Base" in out_list[0].payload["message"] and "Iron Mine" in out_list[0].payload["message"]

            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="T_PlayerA",
                    payload={"player_name": "Alice", "message": "!dellandmark Base"},
                )
            )
            out_del = await ipc.drain_outbox()
            assert len(out_del) == 1 and "Removed landmark 'Base'" in out_del[0].payload["message"]
            assert locations.resolve("Base", owner_id="SteamPlayerA") is None

            logger.info("PASS: Per-player landmarks (!landmark/!landmarks/!dellandmark/[MARK:], isolation, persistence) & TASK_EVENT callbacks verified.")
        finally:
            await kindroid.aclose()


def test_modhttp_and_env_helpers() -> None:
    """Verify ModHttp.ini auto-patcher, folder resolver, and .env updater."""
    from modhttp_helper import (
        is_modhttp_configured,
        patch_modhttp_ini,
        read_env_values,
        resolve_modhttp_path_from_folder,
        write_env_values,
    )

    with tempfile.TemporaryDirectory(prefix="kinthrall_installer_") as tmp:
        tmp_dir = Path(tmp)

        # 1. Creating ModHttp.ini from scratch + idempotent second call
        ini_new = tmp_dir / "ConanSandbox" / "Saved" / "Config" / "Windows" / "ModHttp.ini"
        assert not is_modhttp_configured(ini_new)
        changed, _ = patch_modhttp_ini(ini_new)
        assert changed and is_modhttp_configured(ini_new)
        changed2, _ = patch_modhttp_ini(ini_new)
        assert not changed2

        # 2. Appending cleanly to an existing ModHttp.ini owned by another mod
        ini_other = tmp_dir / "OtherModHttp.ini"
        ini_other.write_text('[SomeOtherMod]\nAllowedOrigin="https://example.com"\n', encoding="utf-8")
        changed3, _ = patch_modhttp_ini(ini_other, host="127.0.0.1", port=8765)
        assert changed3 and is_modhttp_configured(ini_other)
        content = ini_other.read_text(encoding="utf-8")
        assert "[SomeOtherMod]" in content and 'AllowedOrigin="http://127.0.0.1:8765"' in content

        # 3. Folder inference for Single-Player vs Dedicated Server
        sp_root = tmp_dir / "Conan Exiles"
        (sp_root / "ConanSandbox" / "Saved" / "Config" / "Windows").mkdir(parents=True)
        t_sp = resolve_modhttp_path_from_folder(sp_root)
        assert t_sp is not None and t_sp.ini_path.parent.name == "Windows"

        srv_root = tmp_dir / "ConanServer"
        (srv_root / "ConanSandbox" / "Saved" / "Config" / "WindowsServer").mkdir(parents=True)
        t_srv = resolve_modhttp_path_from_folder(srv_root)
        assert t_srv is not None and t_srv.ini_path.parent.name == "WindowsServer"

        # 4. Safe .env read/write preserving custom keys & comments
        env_p = tmp_dir / ".env"
        env_p.write_text("# Comment line\nKINDROID_API_KEY=kn_old\nCUSTOM_FLAG=keep_me\n", encoding="utf-8")
        write_env_values({"KINDROID_API_KEY": "kn_new", "THRALL_INVENTORY_SLOTS": "25"}, env_p)
        vals = read_env_values(env_p)
        assert vals["KINDROID_API_KEY"] == "kn_new"
        assert vals["THRALL_INVENTORY_SLOTS"] == "25"
        assert vals["CUSTOM_FLAG"] == "keep_me"
        assert "# Comment line" in env_p.read_text(encoding="utf-8")

    logger.info("PASS: ModHttp.ini auto-patcher & .env helpers verified.")


def test_gui_updater_helpers() -> None:
    """Verify GitHub Releases version comparison and payload parsing for Kinthrall GUI updater."""
    from gui_launcher import is_newer_version, parse_github_release_payload, parse_version_tuple

    assert parse_version_tuple("v0.4.10") == (0, 4, 10)
    assert parse_version_tuple("0.4.9") == (0, 4, 9)
    assert is_newer_version("v0.4.10", "0.4.9") is True
    assert is_newer_version("v0.4.10", "0.4.10") is False
    assert is_newer_version("v0.4.9", "0.4.10") is False
    assert is_newer_version("v0.5.0", "0.4.10") is True
    assert is_newer_version("v1.0", "0.9.9") is True

    sample_release = {
        "tag_name": "v0.5.0",
        "html_url": "https://github.com/goorooj/Kinthrall/releases/tag/v0.5.0",
        "body": "Added auto-updater and wardrobe fixes.",
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": "Kinthrall_Setup.exe",
                "browser_download_url": "https://github.com/goorooj/Kinthrall/releases/download/v0.5.0/Kinthrall_Setup.exe",
            }
        ],
    }
    info = parse_github_release_payload(sample_release, current_version="0.4.10")
    assert info is not None
    assert info.latest_version == "0.5.0"
    assert info.installer_name == "Kinthrall_Setup.exe"
    assert info.installer_url.endswith("/Kinthrall_Setup.exe")
    # Same or older version -> None
    assert parse_github_release_payload(sample_release, current_version="0.5.0") is None
    assert parse_github_release_payload(sample_release, current_version="0.6.0") is None
    # Draft / prerelease ignored
    assert parse_github_release_payload({**sample_release, "draft": True}, current_version="0.4.10") is None
    assert parse_github_release_payload({**sample_release, "prerelease": True}, current_version="0.4.10") is None
    logger.info("PASS: GUI GitHub release updater helpers verified.")


async def test_mounted_thralls_compatibility() -> None:
    """Verify Mounted Thralls live mode/mounted sync, horseback prompt, and dismount protection."""
    from parser import build_system_prompt
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        cfg = BridgeConfig(
            kindroid_api_key="kn_test",
            ipc_dir=tmp_dir,
            registry_path=tmp_dir / "kin_registry.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            heartbeat_interval_sec=60,
        )
        registry = KinRegistry(cfg.registry_path)
        locations = LocationDirectory(cfg.locations_path)
        ipc = IPCBridge(cfg.ipc_dir)
        kindroid = KindroidClient("kn_test")
        fake_now = [1000.0]
        engine = WorldEngine(cfg, registry, locations, kindroid, ipc, clock=lambda: fake_now[0])

        # Register Kin initially in AUTONOMOUS with a stale target_pos
        await engine.handle_event(
            InboxEvent(
                event_type="KIN_REGISTER",
                thrall_id="thrall_mount_1",
                payload={
                    "thrall_name": "Lianeele",
                    "kin_id": "kin_mount_1",
                    "owner_steam_id": "owner_1",
                    "mode": "AUTONOMOUS",
                    "pos": {"x": 100.0, "y": 200.0, "z": 50.0},
                    "nearby_players_count": 1,
                },
            )
        )
        rec = registry.get("thrall_mount_1")
        assert rec is not None
        rec.target_pos = Position(x=5000.0, y=5000.0, z=50.0)
        rec.target_location_name = "Sepermeru"

        # 1. Player clicks Follow in Conan radial menu & thrall mounts a horse -> STATE_SYNC
        await engine.handle_event(
            InboxEvent(
                event_type="STATE_SYNC",
                thrall_id="thrall_mount_1",
                payload={"mode": "FOLLOW", "is_mounted": True},
            )
        )
        assert rec.mode == ThrallMode.FOLLOW
        assert rec.is_mounted is True
        assert rec.target_pos is None and rec.target_location_name is None

        # 2. System prompt tells Kindroid she is on horseback
        prompt = build_system_prompt(rec, "Let's ride!", location_label="Noob River")
        assert "Mounted=On Horseback" in prompt
        assert "currently riding a horse" in prompt

        # 3. Ground/movement/emote/use/gather tags are suppressed while mounted; CHAT + EQUIP still pass
        mounted_action = parse_action_response(
            'Riding beside you! [CHAT: "On your flank!"] [MODE: FOLLOW] [MOVE: WANDER] [EMOTE: Wave] [USE: Chair] [EQUIP: Bow]'
        )
        cmds = await engine.apply_action_command(rec, mounted_action)
        cmd_types = [c.command_type for c in cmds]
        assert "LOCAL_CHAT" in cmd_types
        assert "EQUIP_WEAPON" in cmd_types
        assert "SET_MODE" not in cmd_types  # redundant FOLLOW skipped while mounted
        assert "MOVE_TO" not in cmd_types
        assert "PLAY_EMOTE" not in cmd_types
        assert "USE_OBJECT" not in cmd_types
        assert rec.is_mounted is True

        # 4. Idle heartbeat & SPAWN_OR_TELEPORT are skipped while mounted
        fake_now[0] += 3600.0
        assert engine.run_heartbeat_pass() == []

        rec.nearby_players_count = 0
        await ipc.drain_outbox()
        await engine.handle_event(
            InboxEvent(
                event_type="PLAYER_PROXIMITY_UPDATE",
                thrall_id="thrall_mount_1",
                payload={"nearby_players_count": 1},
            )
        )
        pending = ipc.read_outbox()
        assert all(c.command_type != "SPAWN_OR_TELEPORT" for c in pending)

        # 5. Explicit [MODE: GUARD] cleanly allows dismount
        dismount_action = parse_action_response('Stopping here. [CHAT: "Dismounting!"] [MODE: GUARD]')
        cmds2 = await engine.apply_action_command(rec, dismount_action)
        assert any(c.command_type == "SET_MODE" and c.payload.get("mode") == "GUARD" for c in cmds2)
        assert rec.is_mounted is False
        assert rec.mode == ThrallMode.GUARD

    logger.info("PASS: Mounted Thralls compatibility (sync, prompt, guards, dismount) verified.")


async def test_client_local_per_owner_serialization() -> None:
    """Verify two CLIENT_LOCAL Kins sharing one owner never overlap on AC_KindroidPlayer."""
    with tempfile.TemporaryDirectory(prefix="conan_kin_local_ser_") as tmpdir:
        tmp = Path(tmpdir)
        cfg = BridgeConfig(
            kindroid_api_key="kn_test",
            ipc_dir=tmp / "ipc",
            registry_path=tmp / "kin_registry.json",
            key_vault_path=tmp / "player_api_keys.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            log_dir=tmp / "logs",
            http_bridge_enabled=False,
        )
        registry = KinRegistry(cfg.registry_path)
        locations = LocationDirectory(cfg.locations_path)
        ipc = IPCBridge(cfg.ipc_dir)
        kindroid = MockKindroidClient(lambda _k, _m, _n: "unused")
        fake_now = [1_800_000_000.0]
        engine = WorldEngine(
            cfg,
            registry,
            locations,
            kindroid,
            ipc,
            clock=lambda: fake_now[0],
        )
        try:
            # Register two CLIENT_LOCAL Kins owned by the same player (Krogan & Ylva)
            for tid, name, kid, x in (
                ("thrall_krogan", "Krogan", "kin_krogan_1", 28006.0),
                ("thrall_ylva", "Ylva", "kin_ylva_2", 28375.0),
            ):
                await engine.handle_event(
                    InboxEvent(
                        event_type="KIN_REGISTER",
                        thrall_id=tid,
                        payload={
                            "thrall_name": name,
                            "kin_id": kid,
                            "owner_steam_id": "wyldcat#06087",
                            "key_mode": "CLIENT_LOCAL",
                            "mode": "GUARD",
                            "current_pos": {"x": x, "y": 7628.0, "z": -1830.0},
                            "nearby_players_count": 1,
                        },
                    )
                )
            await ipc.drain_outbox()

            # Both Kins hear PLAYER_CHAT in the same moment
            for tid in ("thrall_krogan", "thrall_ylva"):
                await engine.handle_event(
                    InboxEvent(
                        event_type="PLAYER_CHAT",
                        thrall_id=tid,
                        payload={
                            "player_name": "Daddy",
                            "message": "Report in, both of you.",
                        },
                    )
                )
            await engine.drain_prompts()

            # Only ONE CLIENT_KINDROID_REQUEST (Krogan) may be emitted while Ylva waits in queue
            batch1 = await ipc.drain_outbox()
            req1 = [c for c in batch1 if c.command_type == "CLIENT_KINDROID_REQUEST"]
            assert len(req1) == 1, f"Expected 1 serialized CLIENT_KINDROID_REQUEST, got {len(req1)}"
            assert req1[0].thrall_id == "thrall_krogan"
            assert "You are ONLY Krogan" in req1[0].payload["prompt"]

            # Krogan replies -> Krogan's LOCAL_CHAT is emitted AND Ylva's queued request dispatches next
            await engine.handle_event(
                InboxEvent(
                    event_type="CLIENT_KINDROID_REPLY",
                    thrall_id="thrall_krogan",
                    payload={"reply": '[CHAT: "I am Krogan, ready at the Wheel."] [TARGET: Hostile]'},
                )
            )
            batch2 = await ipc.drain_outbox()
            chat_krogan = [c for c in batch2 if c.command_type == "LOCAL_CHAT"]
            assert len(chat_krogan) == 1 and chat_krogan[0].thrall_id == "thrall_krogan"
            assert chat_krogan[0].payload["thrall_name"] == "Krogan"

            req2 = [c for c in batch2 if c.command_type == "CLIENT_KINDROID_REQUEST"]
            assert len(req2) == 1, f"Expected Ylva's queued request to dispatch next, got {len(req2)}"
            assert req2[0].thrall_id == "thrall_ylva"
            assert "You are ONLY Ylva" in req2[0].payload["prompt"]

            # Timeout recovery: if Ylva's HTTP call fails/times out on client, >90s flushes next queued item
            await engine.drain_prompts()  # enqueues Krogan->Ylva kin_chat into _client_local_queue
            assert "wyldcat#06087" in engine._client_local_in_flight
            fake_now[0] += 95.0
            flushed = await engine.flush_timed_out_client_local_requests()
            assert flushed == 1
            batch3 = await ipc.drain_outbox()
            req3 = [c for c in batch3 if c.command_type == "CLIENT_KINDROID_REQUEST"]
            assert len(req3) == 1 and req3[0].thrall_id == "thrall_ylva"
        finally:
            await kindroid.aclose()

    logger.info("PASS: Per-owner CLIENT_LOCAL request serialization and timeout recovery verified.")


async def test_spatial_awareness_and_partner_approach() -> None:
    """Verify 3D companion/floor awareness, [MOVE: Companion], auto-walk partner poses, and '/' delimiter."""
    from parser import describe_relative_position

    # Unit check compass & elevation helper
    roof = Position(x=1000.0, y=1000.0, z=600.0)
    basement = Position(x=1000.0, y=1000.0, z=0.0)
    beside = Position(x=1200.0, y=1000.0, z=600.0)
    north_same = Position(x=1000.0, y=0.0, z=600.0)
    assert "2 floors below you" in describe_relative_position(roof, basement, landmark_label="Basement")
    assert "at Basement" in describe_relative_position(roof, basement, landmark_label="Basement")
    assert "2 floors above you" in describe_relative_position(basement, roof)
    assert "right beside you" in describe_relative_position(roof, beside)
    assert "10m N, same floor" == describe_relative_position(roof, north_same)

    with tempfile.TemporaryDirectory(prefix="kinthrall_spatial_") as tmp:
        root = Path(tmp)
        cfg = BridgeConfig(
            kindroid_api_key="test_key",
            ipc_dir=root / "ipc",
            registry_path=root / "kin_registry.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            player_landmarks_path=root / "player_landmarks.json",
            log_dir=root / "logs",
            enabled_addons=("devious_desires",),
        )
        registry = KinRegistry(cfg.registry_path)
        locations = LocationDirectory(
            cfg.locations_path, player_landmarks_path=cfg.player_landmarks_path
        )
        locations.set_personal("owner_1", "Roof", roof)
        locations.set_personal("owner_1", "Basement", basement)
        ipc = IPCBridge(cfg.ipc_dir)

        sent_prompts: list[tuple[str, str]] = []
        reply_queue: list[str] = [
            # 1. Krogan on Roof tries to hug Ylva in Basement using CLIENT_LOCAL '/' delimiter!
            '[CHAT: "Come here for a hug, Ylva!"] [PARTNER_POSE: Hug / Ylva]',
            # 2. Ylva hears cross-floor callout and stays put
            '[CHAT: "I am down in the basement!"]',
            # 3. Ylva reacts once Krogan arrives and triggers the chained Hug
            '[CHAT: "There you are!"]',
            # 4. Krogan explicitly walks to Ylva via [MOVE: to Ylva]
            '[CHAT: "On my way!"] [MOVE: to Ylva]',
        ]

        def mock_reply(kin_id: str, msg: str, _n: int) -> str:
            sent_prompts.append((kin_id, msg))
            return reply_queue.pop(0) if reply_queue else '[CHAT: "Okay."]'

        kindroid = MockKindroidClient(mock_reply)
        fake_now = [1000.0]
        engine = WorldEngine(cfg, registry, locations, kindroid, ipc, clock=lambda: fake_now[0])
        try:
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="thrall_krogan",
                    payload={
                        "thrall_name": "Krogan",
                        "kin_id": "kin_krogan_sp",
                        "owner_steam_id": "owner_1",
                        "mode": "GUARD",
                        "current_pos": roof.model_dump(),
                        "nearby_players_count": 1,
                    },
                )
            )
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="thrall_ylva",
                    payload={
                        "thrall_name": "Ylva",
                        "kin_id": "kin_ylva_sp",
                        "owner_steam_id": "owner_1",
                        "mode": "GUARD",
                        "current_pos": basement.model_dump(),
                        "nearby_players_count": 1,
                    },
                )
            )
            await ipc.drain_outbox()

            # 1. Player on Roof tells Krogan to hug Ylva -> Krogan sees 3D companion & player position!
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    thrall_id="thrall_krogan",
                    payload={
                        "player_name": "Daddy",
                        "message": "Krogan, go hug Ylva",
                        "pos": {"x": 1200.0, "y": 1000.0, "z": 600.0},
                    },
                )
            )
            await engine.drain_prompts(max_cycles=6)

            # Verify Krogan's prompt showed Ylva 2 floors below at Basement and Daddy right beside him
            krogan_prompt = next(msg for kid, msg in sent_prompts if kid == "kin_krogan_sp")
            assert "Ylva (~6m/2 floors below you, at Basement)" in krogan_prompt, krogan_prompt
            assert "Daddy: 2m E, right beside you" in krogan_prompt, krogan_prompt

            # Verify Ylva received a cross-floor callout header instead of same-room "says"
            ylva_prompt = next(msg for kid, msg in sent_prompts if kid == "kin_ylva_sp")
            assert "Krogan (~6m/2 floors above you, at Roof) calls out" in ylva_prompt, ylva_prompt

            # Because Krogan (Roof) and Ylva (Basement) are 2 floors apart, Python MUST emit MOVE_TO
            # instead of immediately failing PLAY_PARTNER_POSE!
            out1 = await ipc.drain_outbox()
            assert not any(c.command_type == "PLAY_PARTNER_POSE" for c in out1)
            move_cmds = [c for c in out1 if c.command_type == "MOVE_TO" and c.thrall_id == "thrall_krogan"]
            assert len(move_cmds) == 1
            assert move_cmds[0].payload["location_name"] == "Ylva"
            assert move_cmds[0].payload["pos"]["z"] == 0.0
            assert "thrall_krogan" in engine._pending_partner_pose_after_move

            # 2. Simulate Krogan walking downstairs -> STATE_SYNC arrives within 2m on Basement floor!
            await engine.handle_event(
                InboxEvent(
                    event_type="STATE_SYNC",
                    thrall_id="thrall_krogan",
                    payload={
                        "current_pos": {"x": 1150.0, "y": 1000.0, "z": 0.0},
                        "nearby_players_count": 1,
                    },
                )
            )
            out2 = await ipc.drain_outbox()
            pp_cmds = [c for c in out2 if c.command_type == "PLAY_PARTNER_POSE"]
            assert len(pp_cmds) == 1, f"Expected chained PLAY_PARTNER_POSE on arrival, got {out2}"
            assert pp_cmds[0].payload["partner_name"] == "Ylva"
            assert pp_cmds[0].payload["label"] == "Hug"
            assert "thrall_krogan" not in engine._pending_partner_pose_after_move
            await engine.drain_prompts(max_cycles=4)
            await ipc.drain_outbox()

            # 3. Direct [MOVE: to Ylva] and [MOVE: Daddy] resolution
            krogan = registry.get("thrall_krogan")
            ylva = registry.get("thrall_ylva")
            assert krogan is not None and ylva is not None
            ylva.current_pos = Position(x=2500.0, y=1000.0, z=0.0)
            await engine.apply_action_command(krogan, parse_action_response('[MOVE: to Ylva]'))
            out3 = await ipc.drain_outbox()
            m_ylva = [c for c in out3 if c.command_type == "MOVE_TO"]
            assert len(m_ylva) == 1 and m_ylva[0].payload["location_name"] == "Ylva"
            assert m_ylva[0].payload["pos"]["x"] == 2500.0

            await engine.apply_action_command(krogan, parse_action_response('[MOVE: Daddy]'))
            out4 = await ipc.drain_outbox()
            m_daddy = [c for c in out4 if c.command_type == "MOVE_TO"]
            assert len(m_daddy) == 1 and m_daddy[0].payload["location_name"] == "Daddy"
            assert m_daddy[0].payload["pos"]["z"] == 600.0

            # 4. Enriched PARTNER_NOT_FOUND includes floor/distance + [MOVE: ...] hint
            krogan.current_pos = roof.model_copy()
            ylva.current_pos = basement.model_copy()
            sent_prompts.clear()
            await engine.handle_event(
                InboxEvent(
                    event_type="POSE_EVENT",
                    thrall_id="thrall_krogan",
                    payload={"status": "PARTNER_NOT_FOUND", "label": "Hug", "partner_name": "Ylva"},
                )
            )
            await engine.drain_prompts(max_cycles=2)
            assert any(
                "2 floors below you" in msg and "[MOVE: Ylva]" in msg
                for _, msg in sent_prompts
            ), sent_prompts

            # 5. '/' delimiter in [EQUIP_ON:] and [UNEQUIP:] for CLIENT_LOCAL prompts
            assert engine._parse_equip_on_arg("Metal Collar / Ylva", "Daddy") == ("Metal Collar", "Ylva")
            assert engine._parse_unequip_entries("Chest / Ylva", "Krogan") == [("CHEST", "Ylva")]
        finally:
            await kindroid.aclose()

    logger.info("PASS: 3D spatial awareness, [MOVE: Companion], auto-approach partner poses, and '/' delimiter verified.")


async def test_duplicate_name_disambiguation_and_combat_tactics() -> None:
    """Verify duplicate Kin name disambiguation across owners + COMBAT_ALERT & [TACTICS:] battle system."""
    from http_bridge import format_command_as_line

    # 1. Parser checks for [TACTICS: ...] variants (including CLIENT_LOCAL '/' delimiter)
    assert parse_action_response('[TACTICS: KO_NAMED]').tactics == ("KO_NAMED", "")
    assert parse_action_response('[TACTICS: KO_TARGET | Dalinsia Snowhunter]').tactics == ("KO_TARGET", "Dalinsia Snowhunter")
    assert parse_action_response('[TACTICS: KO_TARGET / Dalinsia Snowhunter]').tactics == ("KO_TARGET", "Dalinsia Snowhunter")
    assert parse_action_response('[TACTICS: FOCUS | Dalinsia Snowhunter]').tactics == ("FOCUS", "Dalinsia Snowhunter")
    assert parse_action_response('[TACTICS: AVOID_BOSS]').tactics == ("AVOID_BOSS", "")
    assert parse_action_response('[TACTICS: AVOID | Red Mother]').tactics == ("AVOID_TARGET", "Red Mother")
    assert parse_action_response('[TACTICS: LETHAL]').tactics == ("LETHAL", "")

    with tempfile.TemporaryDirectory(prefix="kinthrall_dup_combat_") as tmp:
        root = Path(tmp)
        cfg = BridgeConfig(
            kindroid_api_key="test_key",
            ipc_dir=root / "ipc",
            registry_path=root / "kin_registry.json",
            locations_path=Path(__file__).resolve().parent / "locations.json",
            player_landmarks_path=root / "player_landmarks.json",
            log_dir=root / "logs",
            enabled_addons=("devious_desires", "songweaver"),
            enable_combat_alerts=True,
            combat_alert_cooldown_sec=30.0,
            combat_low_hp_threshold=35.0,
        )
        registry = KinRegistry(cfg.registry_path)
        locations = LocationDirectory(
            cfg.locations_path, player_landmarks_path=cfg.player_landmarks_path
        )
        ipc = IPCBridge(cfg.ipc_dir)

        sent_prompts: list[tuple[str, str]] = []
        reply_queue: list[str] = []

        def mock_reply(kin_id: str, msg: str, _n: int) -> str:
            sent_prompts.append((kin_id, msg))
            return reply_queue.pop(0) if reply_queue else '[CHAT: "Understood."]'

        kindroid = MockKindroidClient(mock_reply)
        fake_now = [2000.0]
        engine = WorldEngine(cfg, registry, locations, kindroid, ipc, clock=lambda: fake_now[0])
        try:
            # Register Player B's Ashley FIRST (far away at Base B) to prove registry order never wins!
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="thrall_ashley_b",
                    payload={
                        "thrall_name": "Ashley",
                        "kin_id": "kin_ashley_b",
                        "owner_steam_id": "otherplayer#12345",
                        "mode": "GUARD",
                        "current_pos": {"x": 90000.0, "y": 90000.0, "z": 0.0},
                        "nearby_players_count": 1,
                    },
                )
            )
            # Register Player A's Ashley & Clara at Base A
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="thrall_ashley_a",
                    payload={
                        "thrall_name": "Ashley",
                        "kin_id": "kin_ashley_a",
                        "owner_steam_id": "wyldcat#06087",
                        "mode": "FOLLOW",
                        "current_pos": {"x": 1000.0, "y": 1000.0, "z": 0.0},
                        "equipped_weapon": "Star Metal Greatsword",
                        "inventory": ["Star Metal Greatsword", "Steel Truncheon", "Songweaver's Lute"],
                        "nearby_players_count": 1,
                    },
                )
            )
            await engine.handle_event(
                InboxEvent(
                    event_type="KIN_REGISTER",
                    thrall_id="thrall_clara_a",
                    payload={
                        "thrall_name": "Clara",
                        "kin_id": "kin_clara_a",
                        "owner_steam_id": "wyldcat#06087",
                        "mode": "GUARD",
                        "current_pos": {"x": 1200.0, "y": 1000.0, "z": 0.0},
                        "nearby_players_count": 1,
                    },
                )
            )
            await ipc.drain_outbox()

            clara_a = registry.get("thrall_clara_a")
            ashley_a = registry.get("thrall_ashley_a")
            ashley_b = registry.get("thrall_ashley_b")
            assert clara_a and ashley_a and ashley_b

            # 2. Clara emits [MOVE: Ashley] & [PARTNER_POSE: Hug | Ashley] -> MUST pick Player A's local Ashley!
            await engine.apply_action_command(clara_a, parse_action_response('[MOVE: Ashley]'))
            out_m = await ipc.drain_outbox()
            mv = [c for c in out_m if c.command_type == "MOVE_TO"]
            assert len(mv) == 1 and mv[0].payload["pos"]["x"] == 1000.0, mv

            await engine.apply_action_command(clara_a, parse_action_response('[PARTNER_POSE: Hug | Ashley]'))
            out_p = await ipc.drain_outbox()
            assert any(c.command_type == "PLAY_PARTNER_POSE" for c in out_p)
            assert clara_a.active_partner_id == "thrall_ashley_a"
            assert ashley_b.active_partner_id == ""

            # 3. Same-room duplicate name disambiguation (Player B brings their Ashley right next to Player A's Ashley)
            ashley_b.current_pos = Position(x=1300.0, y=1000.0, z=0.0)
            sent_prompts.clear()
            reply_queue.append('[CHAT: "I hear you!"]')
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_CHAT",
                    payload={
                        "player_name": "Daddy",
                        "owner_steam_id": "wyldcat#06087",
                        "message": "Ashley, stay sharp!",
                        "pos": {"x": 1050.0, "y": 1000.0, "z": 0.0},
                    },
                )
            )
            await engine.drain_prompts(max_cycles=6)
            # Name-directed chat with owner_steam_id MUST target wyldcat's Ashley first
            assert sent_prompts[0][0] == "kin_ashley_a", sent_prompts
            # Prompt for Player A's Ashley MUST disambiguate Player B's Ashley with owner tag
            assert "Ashley (otherplayer's Kin," in sent_prompts[0][1], sent_prompts[0][1]
            # Forwarded Kin-to-Kin chat to Player B's Ashley MUST label speaker with owner tag
            b_prompts = [msg for kid, msg in sent_prompts if kid == "kin_ashley_b"]
            assert b_prompts and "Ashley (wyldcat's Kin)" in b_prompts[0], b_prompts
            await ipc.drain_outbox()

            # 4. COMBAT_ALERT: Named T4 spotted ahead -> wakes Ashley with magic hint, sets KO_TARGET | Dalinsia Snowhunter!
            sent_prompts.clear()
            reply_queue.append(
                '[CHAT: "I see Dalinsia Snowhunter ahead—switching to my truncheon for her!"] '
                '[TACTICS: KO_TARGET | Dalinsia Snowhunter]'
            )
            await engine.handle_event(
                InboxEvent(
                    event_type="COMBAT_ALERT",
                    thrall_id="thrall_ashley_a",
                    payload={
                        "alert_kind": "NAMED_SPOTTED",
                        "attacker": "Dalinsia Snowhunter [T4 NAMED]",
                        "hp_percent": 100,
                        "nearby_enemies": [
                            "Cimmerian Fighter I (10m)",
                            "Dalinsia Snowhunter [T4 NAMED] (18m)",
                        ],
                    },
                )
            )
            processed = await engine.drain_prompts(max_cycles=4)
            assert processed >= 1
            assert sent_prompts and "Dalinsia Snowhunter [T4 NAMED]" in sent_prompts[0][1]
            assert "[SING:" in sent_prompts[0][1]  # carries Songweaver's Lute!
            assert "[TACTICS:" in sent_prompts[0][1]

            out_t = await ipc.drain_outbox()
            t_cmds = [c for c in out_t if c.command_type == "SET_TACTICS"]
            assert len(t_cmds) == 1
            assert t_cmds[0].payload == {"rule": "KO_TARGET", "target": "Dalinsia Snowhunter"}
            assert format_command_as_line(t_cmds[0]) == "SET_TACTICS|thrall_ashley_a|KO_TARGET|Dalinsia Snowhunter"
            assert ashley_a.combat_tactics == "KO_TARGET"
            assert ashley_a.combat_tactics_target == "Dalinsia Snowhunter"

            # 5. Repeated COMBAT_ALERT within 30s cooldown is throttled (zero extra API calls)
            sent_prompts.clear()
            fake_now[0] += 5.0
            await engine.handle_event(
                InboxEvent(
                    event_type="COMBAT_ALERT",
                    thrall_id="thrall_ashley_a",
                    payload={
                        "alert_kind": "UNDER_ATTACK",
                        "attacker": "Cimmerian Fighter I",
                        "hp_percent": 82,
                        "nearby_enemies": ["Cimmerian Fighter I (2m)"],
                    },
                )
            )
            assert await engine.drain_prompts(max_cycles=4) == 0

            # 6. LOW_HP emergency (28% <= 35%) bypasses normal 30s cooldown once!
            reply_queue.append('[CHAT: "I am badly hurt—pulling back!"] [TARGET: Passive]')
            fake_now[0] += 5.0
            await engine.handle_event(
                InboxEvent(
                    event_type="COMBAT_ALERT",
                    thrall_id="thrall_ashley_a",
                    payload={
                        "alert_kind": "LOW_HP",
                        "attacker": "Red Mother [BOSS]",
                        "hp_percent": 28,
                        "nearby_enemies": ["Red Mother [BOSS] (6m)"],
                    },
                )
            )
            assert await engine.drain_prompts(max_cycles=4) >= 1
            assert any("LOW HP" in msg for _, msg in sent_prompts)
            await ipc.drain_outbox()

            # 7. Sector wake (0 -> 1 player) restores persisted non-LETHAL tactics via SET_TACTICS
            ashley_a.nearby_players_count = 0
            await engine.handle_event(
                InboxEvent(
                    event_type="PLAYER_PROXIMITY_UPDATE",
                    thrall_id="thrall_ashley_a",
                    payload={"nearby_players_count": 1},
                )
            )
            out_wake = await ipc.drain_outbox()
            assert any(
                c.command_type == "SET_TACTICS"
                and c.payload == {"rule": "KO_TARGET", "target": "Dalinsia Snowhunter"}
                for c in out_wake
            ), out_wake
        finally:
            await kindroid.aclose()

    logger.info("PASS: Duplicate Kin name disambiguation, COMBAT_ALERT, and [TACTICS:] battle system verified.")


async def run_all_tests() -> None:
    test_action_tag_parser()
    test_modhttp_and_env_helpers()
    test_gui_updater_helpers()
    await test_kindroid_http_client_retries_and_cooldown()
    await test_full_world_simulation()
    await test_localhost_http_bridge()
    await test_dedup_relative_move_and_client_local_mode()
    await test_devious_desires_addon()
    await test_prompt_coalescing_name_routing_and_latency()
    await test_songweaver_addon()
    await test_v040_features()
    await test_personal_landmarks_and_task_callbacks()
    await test_mounted_thralls_compatibility()
    await test_client_local_per_owner_serialization()
    await test_spatial_awareness_and_partner_approach()
    await test_duplicate_name_disambiguation_and_combat_tactics()
    print("\nALL SIMULATION CHECKS PASSED SUCCESSFULLY.")


if __name__ == "__main__":
    asyncio.run(run_all_tests())
