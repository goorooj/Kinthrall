"""Zero-server-load atomic JSON file IPC bridge between Python and Conan Exiles UE5."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from models import InboxEvent, OutboxCommand, ThrallRecord
from registry import atomic_write_json

logger = logging.getLogger("conan_kindroid_bridge.ipc_bridge")

# Commands suppressed when no human players are near the thrall (unloaded on UE5)
_PROXIMITY_GATED_COMMANDS = frozenset(
    {"LOCAL_CHAT", "MOVE_TO", "EQUIP_WEAPON", "SET_TARGET", "SET_MODE"}
)


class _InboxWatchHandler(FileSystemEventHandler):
    """Watchdog handler that signals an ``asyncio.Event`` when ``inbox.json`` changes."""

    def __init__(
        self,
        inbox_filename: str,
        loop: asyncio.AbstractEventLoop,
        signal_event: asyncio.Event,
    ) -> None:
        super().__init__()
        self._inbox_name = inbox_filename.lower()
        self._loop = loop
        self._event = signal_event

    def _matches(self, path_str: str | bytes) -> bool:
        if isinstance(path_str, bytes):
            path_str = path_str.decode("utf-8", errors="ignore")
        return Path(path_str).name.lower() == self._inbox_name

    def _notify(self) -> None:
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._event.set)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self._notify()

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self._notify()

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory and (
            self._matches(event.src_path)
            or (hasattr(event, "dest_path") and self._matches(event.dest_path))
        ):
            self._notify()


class IPCBridge:
    """Atomic two-file JSON IPC bridge designed for a RAM disk (``IPC_DIR``).

    * ``inbox.json``: Written by the UE5 server mod; atomically read & cleared by Python.
    * ``outbox.json``: Written atomically via temp-file rename by Python; polled every
      ~2 seconds by the UE5 server mod.
    """

    def __init__(self, ipc_dir: Path, *, poll_interval_sec: float = 0.5) -> None:
        self.ipc_dir = ipc_dir
        self.inbox_path = ipc_dir / "inbox.json"
        self.outbox_path = ipc_dir / "outbox.json"
        self.poll_interval_sec = max(0.1, poll_interval_sec)

        self._observer: Observer | None = None
        self._inbox_event = asyncio.Event()
        self._outbox_lock = asyncio.Lock()

        self.ensure_files()

    def ensure_files(self) -> None:
        """Ensure ``IPC_DIR``, ``inbox.json``, and ``outbox.json`` exist."""
        self.ipc_dir.mkdir(parents=True, exist_ok=True)
        if not self.inbox_path.exists():
            atomic_write_json(self.inbox_path, [])
        if not self.outbox_path.exists():
            atomic_write_json(self.outbox_path, [])

    def start_watching(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start the ``watchdog`` filesystem observer on ``IPC_DIR``."""
        if self._observer is not None:
            return
        self.ensure_files()
        handler = _InboxWatchHandler(self.inbox_path.name, loop, self._inbox_event)
        observer = Observer()
        observer.schedule(handler, str(self.ipc_dir), recursive=False)
        observer.daemon = True
        observer.start()
        self._observer = observer
        # Trigger an immediate initial drain in case inbox already has events
        self._inbox_event.set()
        logger.info("Watching IPC directory %s for inbox.json events", self.ipc_dir)

    def stop_watching(self) -> None:
        """Stop the ``watchdog`` filesystem observer cleanly."""
        if self._observer is None:
            return
        try:
            self._observer.stop()
            self._observer.join(timeout=3.0)
        except Exception as exc:
            logger.warning("Error stopping IPC watchdog observer: %s", exc)
        finally:
            self._observer = None

    async def wait_for_events(self) -> list[InboxEvent]:
        """Wait for a filesystem notification (or fallback poll) and drain ``inbox.json``."""
        try:
            await asyncio.wait_for(
                self._inbox_event.wait(), timeout=self.poll_interval_sec
            )
        except asyncio.TimeoutError:
            pass
        self._inbox_event.clear()
        return await asyncio.to_thread(self.read_and_clear_inbox)

    def read_and_clear_inbox(self) -> list[InboxEvent]:
        """Read all pending events from ``inbox.json`` and atomically clear it to ``[]``."""
        if not self.inbox_path.exists():
            return []

        raw_text = ""
        for attempt in range(5):
            try:
                raw_text = self.inbox_path.read_text(encoding="utf-8").strip()
                break
            except (PermissionError, OSError) as exc:
                if attempt == 4:
                    logger.warning("Could not read inbox.json: %s", exc)
                    return []
                time.sleep(0.025 * (attempt + 1))

        if not raw_text or raw_text == "[]":
            return []

        try:
            parsed: Any = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            # File may have been mid-write by UE5 if not renamed atomically; retry next tick
            logger.warning("Transient JSON decode error on inbox.json: %s", exc)
            return []

        if isinstance(parsed, dict) and isinstance(parsed.get("events"), list):
            raw_events = parsed["events"]
        elif isinstance(parsed, list):
            raw_events = parsed
        elif isinstance(parsed, dict):
            raw_events = [parsed]
        else:
            logger.warning("Ignoring unrecognized inbox.json root type: %s", type(parsed))
            raw_events = []

        # Clear inbox atomically immediately after reading
        atomic_write_json(self.inbox_path, [])

        events: list[InboxEvent] = []
        for item in raw_events:
            try:
                events.append(InboxEvent.model_validate(item))
            except ValidationError as exc:
                logger.warning("Skipping malformed inbox event %r: %s", item, exc)

        if events:
            logger.debug("Drained %d event(s) from inbox.json", len(events))
        return events

    def _read_existing_outbox_sync(self) -> list[dict[str, Any]]:
        """Read any commands not yet consumed by the UE5 server from ``outbox.json``."""
        if not self.outbox_path.exists():
            return []
        try:
            raw_text = self.outbox_path.read_text(encoding="utf-8").strip()
            if not raw_text:
                return []
            data = json.loads(raw_text)
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and isinstance(data.get("commands"), list):
                return data["commands"]
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed reading existing outbox.json (will recreate): %s", exc)
        return []

    async def write_commands(self, commands: list[OutboxCommand]) -> int:
        """Append commands to ``outbox.json`` atomically via temp-file rename."""
        if not commands:
            return 0
        async with self._outbox_lock:
            return await asyncio.to_thread(self._append_outbox_sync, commands)

    def _append_outbox_sync(self, commands: list[OutboxCommand]) -> int:
        existing = self._read_existing_outbox_sync()
        serialized_new = [cmd.model_dump(mode="json") for cmd in commands]
        combined = existing + serialized_new
        atomic_write_json(self.outbox_path, combined)
        logger.debug(
            "Appended %d command(s) to outbox.json (total queued: %d)",
            len(serialized_new),
            len(combined),
        )
        return len(serialized_new)

    async def emit_for_thrall(
        self,
        thrall: ThrallRecord,
        commands: list[OutboxCommand],
    ) -> list[OutboxCommand]:
        """Enforce the zero-server-load optimization rule before writing to ``outbox.json``.

        * ``SPAWN_OR_TELEPORT`` is always emitted (used when a player enters a Kin's sector).
        * ``LOCAL_CHAT``, ``MOVE_TO``, ``EQUIP_WEAPON``, ``SET_TARGET``, and ``SET_MODE``
          are emitted ONLY when ``thrall.nearby_players_count > 0``.
        """
        allowed: list[OutboxCommand] = []
        for cmd in commands:
            if (
                cmd.command_type in _PROXIMITY_GATED_COMMANDS
                and thrall.nearby_players_count <= 0
            ):
                logger.debug(
                    "Suppressed %s for hibernated thrall=%s (nearby_players_count=%d)",
                    cmd.command_type,
                    thrall.thrall_id,
                    thrall.nearby_players_count,
                )
                continue
            allowed.append(cmd)

        if allowed:
            await self.write_commands(allowed)
        return allowed

    def read_outbox(self) -> list[OutboxCommand]:
        """Inspect currently queued commands in ``outbox.json`` (useful for tests/diagnostics)."""
        raw_items = self._read_existing_outbox_sync()
        result: list[OutboxCommand] = []
        for item in raw_items:
            try:
                result.append(OutboxCommand.model_validate(item))
            except ValidationError:
                pass
        return result

    async def drain_outbox(self) -> list[OutboxCommand]:
        """Atomically read all queued commands from ``outbox.json`` and clear it to ``[]``."""
        async with self._outbox_lock:
            return await asyncio.to_thread(self._drain_outbox_sync)

    def _drain_outbox_sync(self) -> list[OutboxCommand]:
        raw_items = self._read_existing_outbox_sync()
        if not raw_items:
            return []
        atomic_write_json(self.outbox_path, [])
        result: list[OutboxCommand] = []
        for item in raw_items:
            try:
                result.append(OutboxCommand.model_validate(item))
            except ValidationError as exc:
                logger.warning("Skipping malformed outbox command %r: %s", item, exc)
        return result
