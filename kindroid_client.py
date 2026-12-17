"""Async Kindroid API client with retries, exponential backoff, and per-Kin rate limiting."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import logging
import time
from typing import Any

import httpx

logger = logging.getLogger("conan_kindroid_bridge.kindroid_client")


@dataclass(slots=True)
class CallTiming:
    """Measured latency breakdown for a single Kindroid API call."""

    queue_wait_sec: float
    cooldown_sec: float
    api_sec: float
    total_sec: float
    reply_chars: int
    completed_ts: float


class KindroidAPIError(RuntimeError):
    """Raised when a Kindroid API call fails after exhausting retries."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class KindroidAuthError(KindroidAPIError):
    """Raised on HTTP 401/403 authentication or authorization failures."""


class KindroidClient:
    """Async wrapper for the Kindroid Send Message API.

    Enforces a per-``kin_id`` minimum cooldown (default 6.0 seconds) so API
    quotas, rate limits, and CPU overhead stay minimal while allowing distinct
    Kins to converse concurrently.
    """

    DEFAULT_API_URL = "https://api.kindroid.ai/v1/send-message"

    def __init__(
        self,
        api_key: str,
        api_url: str = DEFAULT_API_URL,
        *,
        cooldown_sec: float = 6.0,
        timeout_sec: float = 120.0,
        connect_timeout_sec: float = 10.0,
        max_retries: int = 3,
        base_backoff_sec: float = 1.5,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.api_url = api_url
        self.cooldown_sec = max(0.0, cooldown_sec)
        self.max_retries = max(0, max_retries)
        self.base_backoff_sec = max(0.1, base_backoff_sec)

        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                timeout=timeout_sec,
                connect=connect_timeout_sec,
                read=timeout_sec,
                write=15.0,
                pool=10.0,
            ),
            transport=transport,
        )
        self._kin_locks: dict[str, asyncio.Lock] = {}
        self._last_call_monotonic: dict[str, float] = {}
        self.last_timing_by_kin: dict[str, CallTiming] = {}
        self._timing_history: dict[str, deque[CallTiming]] = {}

    def _record_timing(self, kin_id: str, timing: CallTiming) -> None:
        self.last_timing_by_kin[kin_id] = timing
        hist = self._timing_history.get(kin_id)
        if hist is None:
            hist = deque(maxlen=25)
            self._timing_history[kin_id] = hist
        hist.append(timing)

    def get_latency_summary(
        self, kin_names: dict[str, str] | None = None
    ) -> dict[str, dict[str, Any]]:
        """Return rolling per-Kin Kindroid API latency stats (seconds)."""
        summary: dict[str, dict[str, Any]] = {}
        for kin_id, hist in self._timing_history.items():
            if not hist:
                continue
            api_vals = [t.api_sec for t in hist]
            tot_vals = [t.total_sec for t in hist]
            last = hist[-1]
            label = (kin_names or {}).get(kin_id) or kin_id
            summary[label] = {
                "kin_id": kin_id,
                "calls": len(hist),
                "last_api_sec": round(last.api_sec, 2),
                "avg_api_sec": round(sum(api_vals) / len(api_vals), 2),
                "min_api_sec": round(min(api_vals), 2),
                "max_api_sec": round(max(api_vals), 2),
                "last_total_sec": round(last.total_sec, 2),
                "avg_total_sec": round(sum(tot_vals) / len(tot_vals), 2),
                "last_reply_chars": last.reply_chars,
            }
        return summary

    def _get_lock(self, kin_id: str) -> asyncio.Lock:
        lock = self._kin_locks.get(kin_id)
        if lock is None:
            lock = asyncio.Lock()
            self._kin_locks[kin_id] = lock
        return lock

    async def _enforce_cooldown(self, kin_id: str) -> None:
        """Sleep only as long as needed to honor the per-Kin minimum cooldown."""
        if self.cooldown_sec <= 0.0:
            return
        last_ts = self._last_call_monotonic.get(kin_id)
        if last_ts is not None:
            elapsed = time.monotonic() - last_ts
            remaining = self.cooldown_sec - elapsed
            if remaining > 0.0:
                logger.debug(
                    "Rate-limit cooldown active for kin_id=%s; sleeping %.2fs",
                    kin_id,
                    remaining,
                )
                await asyncio.sleep(remaining)

    async def send_message(
        self,
        kin_id: str,
        message: str,
        *,
        api_key: str | None = None,
    ) -> str:
        """Send a formatted prompt to a Kindroid AI and return its text reply.

        Serialized per ``kin_id`` with a minimum cooldown between requests.
        Uses *api_key* if provided (per-player key), falling back to ``self.api_key``.
        """
        effective_key = (api_key or "").strip() or self.api_key
        if not effective_key or effective_key == "kn_your_key_here":
            raise KindroidAuthError(
                "KINDROID_API_KEY is missing or still set to the placeholder value."
            )

        headers = {
            "Authorization": f"Bearer {effective_key}",
            "Content-Type": "application/json",
        }
        safe_message = message
        if len(safe_message) > 3990:
            logger.warning(
                "Truncating oversized Kindroid prompt (%d -> 3990 chars) for kin_id=%s",
                len(safe_message),
                kin_id,
            )
            safe_message = safe_message[:3987].rstrip() + "..."

        payload: dict[str, str] = {
            "ai_id": kin_id,
            "message": safe_message,
        }

        lock = self._get_lock(kin_id)
        t_enter = time.monotonic()
        async with lock:
            t_locked = time.monotonic()
            queue_wait_sec = t_locked - t_enter
            await self._enforce_cooldown(kin_id)
            t_api_start = time.monotonic()
            cooldown_sec = t_api_start - t_locked
            try:
                reply = await self._post_with_retries(kin_id, headers, payload)
                t_done = time.monotonic()
                self._record_timing(
                    kin_id,
                    CallTiming(
                        queue_wait_sec=queue_wait_sec,
                        cooldown_sec=cooldown_sec,
                        api_sec=t_done - t_api_start,
                        total_sec=t_done - t_enter,
                        reply_chars=len(reply),
                        completed_ts=time.time(),
                    ),
                )
                return reply
            finally:
                # Stamp completion/attempt time so back-to-back calls respect cooldown
                self._last_call_monotonic[kin_id] = time.monotonic()

    async def _post_with_retries(
        self,
        kin_id: str,
        headers: dict[str, str],
        payload: dict[str, str],
    ) -> str:
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.post(
                    self.api_url,
                    headers=headers,
                    json=payload,
                )

                if response.status_code in (401, 403):
                    raise KindroidAuthError(
                        f"Kindroid authentication failed (HTTP {response.status_code}): "
                        f"{response.text[:200]}",
                        status_code=response.status_code,
                    )

                if response.status_code == 429 or response.status_code >= 500:
                    retry_after = self._parse_retry_after(response)
                    delay = (
                        retry_after
                        if retry_after is not None
                        else self.base_backoff_sec * (2**attempt)
                    )
                    if attempt < self.max_retries:
                        logger.warning(
                            "Transient Kindroid HTTP %d for kin_id=%s "
                            "(attempt %d/%d); retrying in %.2fs",
                            response.status_code,
                            kin_id,
                            attempt + 1,
                            self.max_retries + 1,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    raise KindroidAPIError(
                        f"Kindroid API returned HTTP {response.status_code} after "
                        f"{self.max_retries + 1} attempts: {response.text[:300]}",
                        status_code=response.status_code,
                    )

                if response.status_code >= 400:
                    raise KindroidAPIError(
                        f"Kindroid API client error HTTP {response.status_code}: "
                        f"{response.text[:300]}",
                        status_code=response.status_code,
                    )

                return self._extract_reply_text(response)

            except KindroidAuthError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < self.max_retries:
                    delay = self.base_backoff_sec * (2**attempt)
                    logger.warning(
                        "Network error calling Kindroid for kin_id=%s (%s: %s); "
                        "retrying in %.2fs (attempt %d/%d)",
                        kin_id,
                        type(exc).__name__,
                        exc,
                        delay,
                        attempt + 1,
                        self.max_retries + 1,
                    )
                    await asyncio.sleep(delay)
                    continue
                break

        raise KindroidAPIError(
            f"Kindroid API network failure for kin_id={kin_id}: {type(last_error).__name__}: {last_error}"
        ) from last_error

    @staticmethod
    def _parse_retry_after(response: httpx.Response) -> float | None:
        raw = response.headers.get("Retry-After")
        if not raw:
            return None
        try:
            return max(0.5, float(raw))
        except ValueError:
            return None

    @staticmethod
    def _extract_reply_text(response: httpx.Response) -> str:
        """Extract the AI's reply whether Kindroid returns plain text or JSON."""
        content_type = response.headers.get("content-type", "").lower()
        text = response.text.strip()
        if "application/json" in content_type or (
            text.startswith("{") and text.endswith("}")
        ):
            try:
                data: Any = response.json()
                if isinstance(data, str):
                    return data.strip()
                if isinstance(data, dict):
                    for key in ("reply", "message", "response", "text", "content"):
                        val = data.get(key)
                        if isinstance(val, str):
                            return val.strip()
            except ValueError:
                pass
        return text

    async def aclose(self) -> None:
        """Close the underlying ``httpx.AsyncClient`` connection pool."""
        await self._client.aclose()

    async def __aenter__(self) -> KindroidClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()
