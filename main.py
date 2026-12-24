"""Async entry point for the 24/7 conan_kindroid_bridge middleware service."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from typing import Any, Callable

from config import SERVICE_NAME, BridgeConfig, configure_logging
from http_bridge import LocalHTTPBridge
from ipc_bridge import IPCBridge
from key_vault import KeyVault
from kindroid_client import KindroidClient
from registry import KinRegistry, LocationDirectory
from world_engine import WorldEngine


async def run_service(
    config: BridgeConfig,
    *,
    external_stop_event: asyncio.Event | None = None,
    on_ready: Callable[[WorldEngine], None] | None = None,
) -> None:
    """Initialize all components and run all async loops concurrently until stopped."""
    logger = logging.getLogger(SERVICE_NAME)
    logger.info(
        "Starting %s (IPC_DIR=%s, HEARTBEAT_INTERVAL_SEC=%.0f, API_URL=%s)",
        SERVICE_NAME,
        config.ipc_dir,
        config.heartbeat_interval_sec,
        config.kindroid_api_url,
    )

    if not config.kindroid_api_key or config.kindroid_api_key == "kn_your_key_here":
        logger.warning(
            "KINDROID_API_KEY is unset or using the placeholder from .env.example. "
            "Configure a valid kn_ key in .env before connecting live thralls."
        )

    locations = LocationDirectory(
        config.locations_path,
        player_landmarks_path=config.player_landmarks_path,
    )
    registry = KinRegistry(config.registry_path)
    key_vault = KeyVault(config.key_vault_path)
    ipc_bridge = IPCBridge(
        config.ipc_dir, poll_interval_sec=config.ipc_poll_interval_sec
    )
    kindroid = KindroidClient(
        api_key=config.kindroid_api_key,
        api_url=config.kindroid_api_url,
        cooldown_sec=config.kin_api_cooldown_sec,
    )
    engine = WorldEngine(
        config=config,
        registry=registry,
        locations=locations,
        kindroid=kindroid,
        ipc_bridge=ipc_bridge,
        key_vault=key_vault,
    )

    loop = asyncio.get_running_loop()
    shutdown_event = external_stop_event or asyncio.Event()

    def _trigger_shutdown(sig_name: str) -> None:
        if not shutdown_event.is_set():
            logger.info("Received %s; initiating graceful shutdown...", sig_name)
            shutdown_event.set()
            engine.request_stop()

    # Cross-platform SIGINT / SIGTERM handling (Windows + POSIX)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _trigger_shutdown, sig.name)
        except (NotImplementedError, RuntimeError):
            # Windows ProactorEventLoop does not implement add_signal_handler
            def _win_handler(signum: int, _frame: Any, _name: str = sig.name) -> None:
                loop.call_soon_threadsafe(_trigger_shutdown, _name)

            try:
                signal.signal(sig, _win_handler)
            except (ValueError, OSError):
                pass

    ipc_bridge.start_watching(loop)

    http_bridge: LocalHTTPBridge | None = None
    if config.http_bridge_enabled:
        http_bridge = LocalHTTPBridge(
            engine=engine,
            ipc_bridge=ipc_bridge,
            host=config.http_bridge_host,
            port=config.http_bridge_port,
        )
        await http_bridge.start()

    if on_ready is not None:
        try:
            on_ready(engine)
        except Exception:
            logger.exception("on_ready callback raised an exception")

    tasks: list[asyncio.Task[Any]] = [
        asyncio.create_task(engine.ipc_inbox_loop(), name="ipc_inbox_loop"),
        asyncio.create_task(
            engine.prompt_dispatcher_loop(), name="prompt_dispatcher_loop"
        ),
        asyncio.create_task(engine.virtual_travel_loop(), name="virtual_travel_loop"),
        asyncio.create_task(engine.heartbeat_loop(), name="heartbeat_loop"),
    ]

    try:
        # Wait until either a shutdown signal arrives or a core task crashes unexpectedly
        wait_shutdown = asyncio.create_task(shutdown_event.wait(), name="shutdown_wait")
        done, _ = await asyncio.wait(
            [*tasks, wait_shutdown],
            return_when=asyncio.FIRST_COMPLETED,
        )
        if wait_shutdown not in done:
            # A background task exited unexpectedly; surface its exception if any
            for finished in done:
                exc = finished.exception()
                if exc is not None:
                    logger.error(
                        "Background task %s crashed: %s", finished.get_name(), exc
                    )
                    raise exc
        else:
            wait_shutdown.result()
        if not wait_shutdown.done():
            wait_shutdown.cancel()
    except asyncio.CancelledError:
        logger.info("Service cancelled; shutting down...")
    finally:
        logger.info("Stopping background loops and persisting state...")
        engine.request_stop()
        ipc_bridge.stop_watching()
        if http_bridge is not None:
            await http_bridge.stop()

        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        await engine.songweaver.aclose()
        await kindroid.aclose()
        registry.save()
        logger.info(
            "Saved %d Kin record(s) to %s. %s stopped cleanly.",
            len(registry),
            config.registry_path,
            SERVICE_NAME,
        )


def main() -> int:
    """CLI entry point for ``conan_kindroid_bridge``."""
    config = BridgeConfig.from_env()
    logger = configure_logging(config.log_dir, config.log_level)

    try:
        asyncio.run(run_service(config))
        return 0
    except KeyboardInterrupt:
        logger.info("Interrupted by user; exiting.")
        return 0
    except Exception:
        logger.exception("Fatal error in %s", SERVICE_NAME)
        return 1
    finally:
        logging.shutdown()


if __name__ == "__main__":
    sys.exit(main())
