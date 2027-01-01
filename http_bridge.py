"""Lightweight localhost-only asyncio HTTP bridge for Conan Exiles UE5 Start Http Request.

Exposes zero-dependency HTTP/1.1 endpoints bound strictly to 127.0.0.1 so the
UE5 Conan Exiles Enhanced dedicated server mod can communicate with Python
natively via its built-in ``Start Http Request`` node:

* ``GET  /health``          -> Service liveness & registered Kin count
* ``GET  /bootstrap``       -> Saved Kins JSON for UE5 post-restart auto-rebind
* ``GET  /bootstrap/lines`` -> Saved Kins as pipe-delimited lines (zero JSON parser in UE5)
* ``GET  /outbox``          -> Drains queued commands as JSON ``{"commands": [...]}``
* ``GET  /outbox/lines``    -> Drains queued commands as pipe-delimited plain-text lines
                               (zero JSON parser needed in UE5 Blueprints!)
* ``POST /inbox``           -> Accepts InboxEvent JSON (single object, list, or
                               ``{"events": [...]}``) and routes directly to WorldEngine
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError

from ipc_bridge import IPCBridge
from models import InboxEvent, OutboxCommand, ThrallRecord
from world_engine import WorldEngine

logger = logging.getLogger("conan_kindroid_bridge.http_bridge")

MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MB safety cap


def _clean_field(value: Any) -> str:
    """Sanitize a field for pipe/tilde-delimited UE5 output."""
    if value is None:
        return ""
    text = str(value)
    return text.replace("\r", " ").replace("\n", " ").replace("|", "/").replace("~~", "-")


def format_command_as_line(cmd: OutboxCommand) -> str:
    """Serialize an ``OutboxCommand`` into a single pipe-delimited line for UE5."""
    p = cmd.payload
    ctype = cmd.command_type
    tid = _clean_field(cmd.thrall_id)

    if ctype == "LOCAL_CHAT":
        return "|".join(
            [
                "LOCAL_CHAT",
                tid,
                _clean_field(p.get("thrall_name", "")),
                _clean_field(p.get("message", "")),
            ]
        )

    if ctype == "SET_MODE":
        return "|".join(["SET_MODE", tid, _clean_field(p.get("mode", "GUARD"))])

    if ctype == "MOVE_TO":
        pos = p.get("pos") or {}
        return "|".join(
            [
                "MOVE_TO",
                tid,
                f"{float(pos.get('x', 0.0)):.2f}",
                f"{float(pos.get('y', 0.0)):.2f}",
                f"{float(pos.get('z', 0.0)):.2f}",
                _clean_field(p.get("location_name", "")),
            ]
        )

    if ctype == "EQUIP_WEAPON":
        return "|".join(["EQUIP_WEAPON", tid, _clean_field(p.get("weapon", ""))])

    if ctype == "WARDROBE":
        fields = [
            "WARDROBE",
            tid,
            _clean_field(p.get("action", "UNEQUIP")) or "UNEQUIP",
            _clean_field(p.get("target", "ALL")) or "ALL",
        ]
        partner = _clean_field(p.get("partner", ""))
        if partner:
            fields.append(partner)
        return "|".join(fields)

    if ctype == "SET_TARGET":
        return "|".join(["SET_TARGET", tid, _clean_field(p.get("target", "Hostile"))])

    if ctype == "SET_TACTICS":
        rule = _clean_field(p.get("rule", "LETHAL")).upper() or "LETHAL"
        target = _clean_field(p.get("target", "")) or "NONE"
        return "|".join(["SET_TACTICS", tid, rule, target])

    if ctype == "USE_OBJECT":
        return "|".join(["USE_OBJECT", tid, _clean_field(p.get("object", ""))])

    if ctype == "PLAY_EMOTE":
        return "|".join(["PLAY_EMOTE", tid, _clean_field(p.get("emote", ""))])

    if ctype == "PLAY_POSE":
        return "|".join(
            [
                "PLAY_POSE",
                tid,
                _clean_field(p.get("layer", "POSE")) or "POSE",
                _clean_field(p.get("montage", "")) or "NONE",
                _clean_field(p.get("label", "")) or "Pose",
            ]
        )

    if ctype == "PLAY_POSE_AT":
        return "|".join(
            [
                "PLAY_POSE_AT",
                tid,
                _clean_field(p.get("furniture_query", "SEAT")) or "SEAT",
                _clean_field(p.get("layer", "POSE")) or "POSE",
                _clean_field(p.get("montage", "")) or "NONE",
                _clean_field(p.get("label", "")) or "Pose",
            ]
        )

    if ctype == "SET_INVENTORY_SLOTS":
        return "|".join(
            [
                "SET_INVENTORY_SLOTS",
                tid,
                str(max(0, int(p.get("slots", 20)))),
            ]
        )

    if ctype == "GATHER_RESOURCE":
        return "|".join(
            [
                "GATHER_RESOURCE",
                tid,
                _clean_field(p.get("category", "ANY")) or "ANY",
                _clean_field(p.get("tool_name", "")) or "NONE",
            ]
        )

    if ctype == "CRAFT_ITEM":
        return "|".join(
            [
                "CRAFT_ITEM",
                tid,
                _clean_field(p.get("station_query", "ANY")) or "ANY",
                str(int(p.get("recipe_id", 0))),
                str(max(1, int(p.get("count", 1)))),
                _clean_field(p.get("ingredients_csv", "")) or "NONE",
                _clean_field(p.get("recipe_label", "Item")) or "Item",
            ]
        )

    if ctype == "TRANSFER_ITEM":
        return "|".join(
            [
                "TRANSFER_ITEM",
                tid,
                _clean_field(p.get("direction", "STORE")) or "STORE",
                _clean_field(p.get("station_query", "Chest")) or "Chest",
                str(int(p.get("item_template_id", 0))),
                str(int(p.get("quantity", 0))),
            ]
        )

    if ctype == "PLAY_PARTNER_POSE":
        return "|".join(
            [
                "PLAY_PARTNER_POSE",
                tid,
                _clean_field(p.get("partner_name", "NEAREST")),
                _clean_field(p.get("thrall_montage", "")),
                _clean_field(p.get("partner_montage", "")),
                _clean_field(p.get("label", "")),
            ]
        )

    if ctype == "CAST_SPELL":
        pos = p.get("pos") or {}
        dpos = p.get("dest_pos") or {}
        # Never emit empty pipe segments ("||") because UE5 ParseIntoArray
        # defaults to CullEmptyStrings=true, which would shift CasterPos/DestPos!
        return "|".join(
            [
                "CAST_SPELL",
                tid or "PLAYER",
                _clean_field(p.get("caster_type", "PLAYER")) or "PLAYER",
                _clean_field(p.get("caster_name", "")) or "Unknown",
                _clean_field(p.get("effect_type", "VFX_ONLY")) or "VFX_ONLY",
                f"{float(p.get('radius_m', 12.0)):.1f}",
                f"{float(p.get('magnitude', 50.0)):.1f}",
                _clean_field(p.get("target_filter", "ALL")) or "ALL",
                _clean_field(p.get("vfx_key", "Sparks")) or "Sparks",
                _clean_field(p.get("sound_cue", "LYRE_MYSTIC")) or "LYRE_MYSTIC",
                _clean_field(p.get("extra_param", "")) or "NONE",
                f"{float(pos.get('x', 0.0)):.2f}",
                f"{float(pos.get('y', 0.0)):.2f}",
                f"{float(pos.get('z', 0.0)):.2f}",
                f"{float(dpos.get('x', 0.0)):.2f}",
                f"{float(dpos.get('y', 0.0)):.2f}",
                f"{float(dpos.get('z', 0.0)):.2f}",
            ]
        )

    if ctype == "SPAWN_OR_TELEPORT":
        pos = p.get("pos") or {}
        tpos = p.get("target_pos")
        has_target = "1" if isinstance(tpos, dict) else "0"
        tx = f"{float(tpos.get('x', 0.0)):.2f}" if isinstance(tpos, dict) else "0.00"
        ty = f"{float(tpos.get('y', 0.0)):.2f}" if isinstance(tpos, dict) else "0.00"
        tz = f"{float(tpos.get('z', 0.0)):.2f}" if isinstance(tpos, dict) else "0.00"
        return "|".join(
            [
                "SPAWN_OR_TELEPORT",
                tid,
                _clean_field(p.get("thrall_name", "")),
                f"{float(pos.get('x', 0.0)):.2f}",
                f"{float(pos.get('y', 0.0)):.2f}",
                f"{float(pos.get('z', 0.0)):.2f}",
                _clean_field(p.get("mode", "GUARD")),
                _clean_field(p.get("equipped_weapon", "Fists")),
                _clean_field(p.get("combat_target", "Hostile")),
                has_target,
                tx,
                ty,
                tz,
            ]
        )

    if ctype == "CLIENT_KINDROID_REQUEST":
        return "|".join(
            [
                "CLIENT_KINDROID_REQUEST",
                tid,
                _clean_field(p.get("owner_steam_id", "")),
                _clean_field(p.get("kin_id", "")),
                _clean_field(p.get("prompt", "")),
            ]
        )

    return f"{ctype}|{tid}"


def format_bootstrap_line(thrall: ThrallRecord) -> str:
    """Serialize a saved ``ThrallRecord`` into a pipe-delimited line for UE5 post-restart auto-rebind.

    API keys are NEVER included (they remain strictly server-side or on the owner's PC).
    Format:
        kin_id|thrall_name|owner_steam_id|key_mode|mode|x|y|z|equipped_weapon|combat_target
    """
    return "|".join(
        [
            _clean_field(thrall.kin_id),
            _clean_field(thrall.thrall_name),
            _clean_field(thrall.owner_steam_id),
            _clean_field(thrall.key_mode.value),
            _clean_field(thrall.mode.value),
            f"{thrall.current_pos.x:.2f}",
            f"{thrall.current_pos.y:.2f}",
            f"{thrall.current_pos.z:.2f}",
            _clean_field(thrall.equipped_weapon),
            _clean_field(thrall.combat_target),
        ]
    )


class LocalHTTPBridge:
    """Asyncio localhost HTTP/1.1 server bridging UE5 ``Start Http Request`` to ``WorldEngine``."""

    def __init__(
        self,
        engine: WorldEngine,
        ipc_bridge: IPCBridge,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
    ) -> None:
        self.engine = engine
        self.ipc_bridge = ipc_bridge
        self.host = host
        self.port = port
        self._server: asyncio.AbstractServer | None = None

    @property
    def bound_port(self) -> int:
        """Actual bound port (useful when initialized with ``port=0`` in tests)."""
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def start(self) -> None:
        """Bind and start listening on ``host:port``."""
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.port,
        )
        logger.info(
            "Localhost HTTP bridge listening on http://%s:%d "
            "(GET /outbox, GET /outbox/lines, GET /bootstrap/lines, POST /inbox, GET /health)",
            self.host,
            self.bound_port,
        )

    async def stop(self) -> None:
        """Close the listening socket cleanly."""
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()
        self._server = None
        logger.info("Localhost HTTP bridge stopped.")

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            request_line_bytes = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not request_line_bytes:
                return

            request_line = request_line_bytes.decode("utf-8", errors="replace").strip()
            parts = request_line.split()
            if len(parts) < 2:
                await self._send_response(
                    writer, 400, "Bad Request", "application/json", '{"error":"Malformed request line"}'
                )
                return

            method = parts[0].upper()
            raw_target = parts[1]
            parsed_url = urlsplit(raw_target)
            path = parsed_url.path.rstrip("/") or "/"
            query = parse_qs(parsed_url.query)

            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("utf-8", errors="replace").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_length = 0
            if "content-length" in headers:
                try:
                    content_length = max(0, int(headers["content-length"]))
                except ValueError:
                    content_length = 0

            if content_length > MAX_BODY_BYTES:
                await self._send_response(
                    writer, 413, "Payload Too Large", "application/json", '{"error":"Payload too large"}'
                )
                return

            body_bytes = (
                await asyncio.wait_for(reader.readexactly(content_length), timeout=15.0)
                if content_length > 0
                else b""
            )
            body_text = body_bytes.decode("utf-8", errors="replace").strip()

            await self._dispatch(writer, method, path, query, body_text)
        except asyncio.TimeoutError:
            pass
        except Exception as exc:
            logger.debug("HTTP client handler error: %s", exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _dispatch(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        query: dict[str, list[str]],
        body_text: str,
    ) -> None:
        if method == "GET" and path == "/health":
            payload = json.dumps(
                {
                    "status": "ok",
                    "registered_kins": len(self.engine.registry),
                    "active_addons": sorted(self.engine.active_addons),
                    "pending_prompts": self.engine.pending_prompt_count(),
                    "latency_stats": self.engine.get_latency_summary(),
                }
            )
            await self._send_response(writer, 200, "OK", "application/json", payload)
            return

        if method == "GET" and path == "/bootstrap":
            kins = self.engine.registry.all()
            fmt = (query.get("format", ["json"])[0]).lower()
            if fmt == "lines":
                lines = "~~".join(format_bootstrap_line(k) for k in kins)
                await self._send_response(
                    writer, 200, "OK", "text/plain; charset=utf-8", lines
                )
                return
            payload = json.dumps(
                {
                    "kins": [
                        {
                            "thrall_id": k.thrall_id,
                            "kin_id": k.kin_id,
                            "thrall_name": k.thrall_name,
                            "owner_steam_id": k.owner_steam_id,
                            "key_mode": k.key_mode.value,
                            "mode": k.mode.value,
                            "current_pos": k.current_pos.model_dump(),
                            "equipped_weapon": k.equipped_weapon,
                            "combat_target": k.combat_target,
                        }
                        for k in kins
                    ]
                },
                ensure_ascii=False,
            )
            await self._send_response(
                writer, 200, "OK", "application/json; charset=utf-8", payload
            )
            return

        if method == "GET" and path == "/bootstrap/lines":
            kins = self.engine.registry.all()
            lines = "~~".join(format_bootstrap_line(k) for k in kins)
            await self._send_response(
                writer, 200, "OK", "text/plain; charset=utf-8", lines
            )
            return

        if method == "GET" and path == "/outbox":
            commands = await self.ipc_bridge.drain_outbox()
            fmt = (query.get("format", ["json"])[0]).lower()
            if fmt == "lines":
                lines = "~~".join(format_command_as_line(c) for c in commands)
                await self._send_response(
                    writer, 200, "OK", "text/plain; charset=utf-8", lines
                )
                return
            payload = json.dumps(
                {"commands": [c.model_dump(mode="json") for c in commands]},
                ensure_ascii=False,
            )
            await self._send_response(
                writer, 200, "OK", "application/json; charset=utf-8", payload
            )
            return

        if method == "GET" and path == "/outbox/lines":
            commands = await self.ipc_bridge.drain_outbox()
            lines = "~~".join(format_command_as_line(c) for c in commands)
            await self._send_response(
                writer, 200, "OK", "text/plain; charset=utf-8", lines
            )
            return

        if method == "POST" and path == "/inbox":
            events, err = self._parse_inbox_payload(body_text)
            if err is not None:
                await self._send_response(
                    writer,
                    400,
                    "Bad Request",
                    "application/json",
                    json.dumps({"error": err}),
                )
                return

            for event in events:
                await self.engine.handle_event(event)

            await self._send_response(
                writer,
                200,
                "OK",
                "application/json",
                json.dumps({"accepted": len(events)}),
            )
            return

        await self._send_response(
            writer,
            404,
            "Not Found",
            "application/json",
            json.dumps({"error": f"Unknown route {method} {path}"}),
        )

    @staticmethod
    def _parse_inbox_payload(body_text: str) -> tuple[list[InboxEvent], str | None]:
        if not body_text:
            return [], None
        try:
            parsed: Any = json.loads(body_text, strict=False)
        except json.JSONDecodeError as exc:
            logger.warning("HTTP /inbox invalid JSON (%s): %.200r", exc, body_text)
            return [], f"Invalid JSON: {exc}"

        if isinstance(parsed, dict) and isinstance(parsed.get("events"), list):
            raw_items = parsed["events"]
        elif isinstance(parsed, list):
            raw_items = parsed
        elif isinstance(parsed, dict):
            raw_items = [parsed]
        else:
            return [], "Expected JSON object or array of events"

        events: list[InboxEvent] = []
        for item in raw_items:
            try:
                events.append(InboxEvent.model_validate(item))
            except ValidationError as exc:
                logger.warning("HTTP /inbox skipped malformed event %r: %s", item, exc)
        return events, None

    @staticmethod
    async def _send_response(
        writer: asyncio.StreamWriter,
        status_code: int,
        reason: str,
        content_type: str,
        body: str,
    ) -> None:
        body_bytes = body.encode("utf-8")
        head = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body_bytes)}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        writer.write(head + body_bytes)
        await writer.drain()
