"""PRIME SRC V9.0 — Centralized Progress Update Manager.

Enforces a unified default progress update interval of EXACTLY 4.0 seconds
across Download, Upload, Clone, Auto-Forward, Video Processing, and PDF
Processing, while preserving:
- FloodWait protection with adaptive backoff & gradual recovery
- Per-message concurrency serialization (prevents overlapping edits)
- Duplicate-text suppression (avoids MessageNotModifiedError spam)
- Immediate reporting for task completion and critical errors (force=True)
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

logger = logging.getLogger("prime_progress_manager")

# EXACT default interval required by PRIME SRC V9.0
DEFAULT_PROGRESS_INTERVAL: float = 4.0


def get_progress_interval(env_var: str = "PROGRESS_UPDATE_INTERVAL", default: float = DEFAULT_PROGRESS_INTERVAL) -> float:
    """Resolve the configured progress edit interval in seconds.

    Defaults to EXACTLY 4.0 seconds when unset or invalid.
    """
    raw = os.getenv(env_var, "").strip()
    if not raw:
        return float(default)
    try:
        val = float(raw)
        if val <= 0:
            return float(default)
        return max(1.0, val)
    except (TypeError, ValueError):
        return float(default)


@dataclass
class _MessageSlot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_edit_at: float = 0.0
    last_text: str = ""
    backoff_until: float = 0.0
    current_interval: float = DEFAULT_PROGRESS_INTERVAL
    suppressed_count: int = 0
    sent_count: int = 0
    flood_count: int = 0


class ProgressManager:
    """Centralized, FloodWait-safe progress edit throttler.

    Keys edits by `(chat_id, msg_id)` (or any hashable task/message key) so
    multiple simultaneous workers targeting the same Telegram message never
    exceed the configured update interval or race each other.
    """

    def __init__(
        self,
        default_interval: Optional[float] = None,
        max_interval: float = 20.0,
        recovery_factor: float = 0.97,
        backoff_multiplier: float = 1.5,
        flood_pad_seconds: float = 1.0,
    ) -> None:
        self.base_interval: float = float(
            default_interval if default_interval is not None else get_progress_interval()
        )
        self.max_interval: float = max(self.base_interval, float(max_interval))
        self.recovery_factor: float = float(recovery_factor)
        self.backoff_multiplier: float = float(backoff_multiplier)
        self.flood_pad_seconds: float = float(flood_pad_seconds)
        self._slots: Dict[Any, _MessageSlot] = {}

    def _slot(self, key: Any) -> _MessageSlot:
        slot = self._slots.get(key)
        if slot is None:
            slot = _MessageSlot(current_interval=self.base_interval)
            self._slots[key] = slot
        return slot

    def clear_key(self, key: Any) -> None:
        """Remove tracking state for a finished or deleted status message."""
        self._slots.pop(key, None)

    def should_emit(
        self,
        key: Any,
        text: Optional[str] = None,
        *,
        force: bool = False,
        min_interval: Optional[float] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Check whether an edit/callback should fire right now.

        - `force=True` (completion / critical error) bypasses the time interval
          and duplicate check, while still respecting active FloodWait backoff.
        """
        t = time.monotonic() if now is None else float(now)
        slot = self._slot(key)

        if t < slot.backoff_until:
            slot.suppressed_count += 1
            return False

        if not force:
            eff_interval = max(
                float(min_interval) if min_interval is not None else slot.current_interval,
                slot.current_interval,
            )
            if slot.last_edit_at > 0.0 and (t - slot.last_edit_at) < eff_interval:
                slot.suppressed_count += 1
                return False
            if text is not None and text == slot.last_text:
                slot.suppressed_count += 1
                return False

        return True

    def record_success(self, key: Any, text: str = "", now: Optional[float] = None) -> None:
        t = time.monotonic() if now is None else float(now)
        slot = self._slot(key)
        slot.last_edit_at = t
        if text is not None:
            slot.last_text = text
        slot.sent_count += 1
        slot.current_interval = max(self.base_interval, slot.current_interval * self.recovery_factor)

    def record_flood(self, key: Any, wait_seconds: float, now: Optional[float] = None) -> float:
        t = time.monotonic() if now is None else float(now)
        slot = self._slot(key)
        wait_s = max(1.0, float(wait_seconds or 1.0)) + self.flood_pad_seconds
        slot.backoff_until = max(slot.backoff_until, t + wait_s)
        slot.current_interval = min(self.max_interval, slot.current_interval * self.backoff_multiplier)
        slot.flood_count += 1
        return slot.backoff_until

    def backoff_remaining(self, key: Any, now: Optional[float] = None) -> float:
        t = time.monotonic() if now is None else float(now)
        slot = self._slots.get(key)
        if not slot or slot.backoff_until <= t:
            return 0.0
        return slot.backoff_until - t

    def current_interval(self, key: Any) -> float:
        slot = self._slots.get(key)
        return slot.current_interval if slot else self.base_interval

    def stats(self, key: Any = None) -> Dict[str, Any]:
        if key is not None:
            slot = self._slots.get(key)
            if not slot:
                return {"interval": self.base_interval, "sent": 0, "suppressed": 0, "floods": 0}
            return {
                "interval": round(slot.current_interval, 2),
                "sent": slot.sent_count,
                "suppressed": slot.suppressed_count,
                "floods": slot.flood_count,
                "backoff_remaining": round(self.backoff_remaining(key), 2),
            }
        return {
            "base_interval": self.base_interval,
            "tracked_keys": len(self._slots),
            "total_sent": sum(s.sent_count for s in self._slots.values()),
            "total_suppressed": sum(s.suppressed_count for s in self._slots.values()),
            "total_floods": sum(s.flood_count for s in self._slots.values()),
        }

    async def edit_guarded(
        self,
        key: Any,
        text: str,
        edit_coro_factory: Callable[[], Awaitable[Any]],
        *,
        force: bool = False,
        critical: bool = False,
        timeout_s: float = 15.0,
        flood_remaining_fn: Optional[Callable[[], float]] = None,
    ) -> str:
        """Execute a Telegram message edit under centralized lock, interval, and FloodWait guard.

        Returns one of: ``'ok'``, ``'skipped'``, ``'flood'``, ``'error'``.
        When ``critical=True`` (e.g., final completion or fatal error), interval and
        duplicate checks are bypassed immediately.
        """
        slot = self._slot(key)
        eff_force = bool(force or critical)

        # Fast path before waiting on the lock (skip unless forced)
        if not eff_force and not self.should_emit(key, text, force=False):
            return "skipped"

        if slot.lock.locked() and not eff_force:
            slot.suppressed_count += 1
            return "skipped"

        async with slot.lock:
            now = time.monotonic()
            if flood_remaining_fn is not None:
                try:
                    ext_rem = float(flood_remaining_fn() or 0.0)
                except Exception:
                    ext_rem = 0.0
                if ext_rem > 0:
                    self.record_flood(key, ext_rem, now=now)
                    return "flood"

            if not self.should_emit(key, text, force=eff_force, now=now):
                return "skipped"

            try:
                await asyncio.wait_for(edit_coro_factory(), timeout=timeout_s)
                self.record_success(key, text, now=time.monotonic())
                return "ok"
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                ext_rem = 0.0
                if flood_remaining_fn is not None:
                    try:
                        ext_rem = float(flood_remaining_fn() or 0.0)
                    except Exception:
                        ext_rem = 0.0
                self.record_flood(key, max(10.0, ext_rem))
                return "flood"
            except Exception as exc:
                name = type(exc).__name__
                if name == "MessageNotModifiedError":
                    self.record_success(key, text, now=time.monotonic())
                    return "ok"
                if "FloodWait" in name:
                    wait_s = int(getattr(exc, "seconds", 1) or 1)
                    self.record_flood(key, wait_s)
                    logger.warning("Progress edit FloodWait %ss on key=%s (interval=%.1fs)", wait_s, key, slot.current_interval)
                    return "flood"
                return "error"


# Global shared instance used by Download, Upload, Clone, Auto-Forward, Video & PDF pipelines
PROGRESS_MANAGER = ProgressManager(default_interval=get_progress_interval())
