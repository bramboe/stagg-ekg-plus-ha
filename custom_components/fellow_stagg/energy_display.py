"""Energy saving: switch the standby clock off while the kettle is unused.

With the clock off (`clockmode 0`) the kettle turns its backlight off in standby once its
own idle timer runs out. This is the only code that saves and restores the clock mode for
energy saving; energy_saving.py covers the other settings and the switch enables both.
The user's clock mode is stored on disk before the write: a Home Assistant restart in the
middle of the night must not lose it.
"""
from __future__ import annotations

import logging
from datetime import time
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
DEFAULT_START = time(22, 0)
DEFAULT_END = time(7, 0)
DEFAULT_IDLE_MINUTES = 10
MIN_IDLE_MINUTES = 1
MAX_IDLE_MINUTES = 240
WAKE_RETRY_SECONDS = 15
SLEEP_RETRY_SECONDS = 300


def energy_display_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.energy_display.{entry_id}")


def in_window(now: time, start: time, end: time) -> bool:
    """True inside [start, end); may cross midnight. Equal times mean all day."""
    if start == end:
        return True
    if start < end:
        return start <= now < end
    return now >= start or now < end


class EnergyDisplay:
    """Decide when the standby clock should be off, and restore it afterwards."""

    def __init__(self, coordinator, entry) -> None:
        self._coordinator = coordinator
        self._entry = entry
        self._store = energy_display_store(coordinator.hass, entry.entry_id)
        self.enabled = False  # owned and restored by the Energy saving switch
        self.start = DEFAULT_START
        self.end = DEFAULT_END
        self.idle_minutes = DEFAULT_IDLE_MINUTES
        # Clock mode to restore; not None means the display was switched off by us.
        self.saved_clock_mode: int | None = None
        self._off_seen = False
        self._wake_requested = False
        self._first_reading = True
        self._signature: tuple | None = None
        self._last_activity = monotonic()
        self._sleep_attempt: float | None = None
        self._wake_attempt: float | None = None
        self._failed = False
        self._busy = False

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.start = dt_util.parse_time(stored.get("start") or "") or DEFAULT_START
        self.end = dt_util.parse_time(stored.get("end") or "") or DEFAULT_END
        self.idle_minutes = int(stored.get("idle_minutes", DEFAULT_IDLE_MINUTES))
        saved = stored.get("saved_clock_mode")
        self.saved_clock_mode = saved if saved in (1, 2) else None

    async def _async_save(self) -> None:
        await self._store.async_save({
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "idle_minutes": self.idle_minutes,
            "saved_clock_mode": self.saved_clock_mode,
        })

    async def async_configure(self, **changes: Any) -> None:
        """Change start/end/idle_minutes and apply the result right away."""
        for key, value in changes.items():
            setattr(self, key, value)
        await self._async_save()
        self.evaluate()
        self._coordinator.async_update_listeners()

    async def async_adopt(self, clock_mode: Any) -> None:
        """Take over the clock mode saved by the switch in 1.5.0b1 to 1.5.0b6."""
        if self.saved_clock_mode is None and clock_mode in (1, 2):
            self.saved_clock_mode = clock_mode
            await self._async_save()

    @callback
    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        self.evaluate()
        self._coordinator.async_update_listeners()

    async def async_clock_mode_chosen(self) -> None:
        """An explicit clock choice in Home Assistant replaces the mode to restore."""
        self._last_activity = monotonic()
        await self._async_forget()

    async def _async_forget(self) -> None:
        self._off_seen = False
        self._wake_requested = False
        self._sleep_attempt = self._wake_attempt = None
        if self.saved_clock_mode is not None:
            self.saved_clock_mode = None
            await self._async_save()

    @callback
    def evaluate(self, _now=None) -> None:
        """Track use of the kettle and start a clock write when one is needed."""
        data = self._coordinator.data
        now = monotonic()
        if not data or not self._coordinator.last_update_success:
            # Unknown use (Wi-Fi drops while heating on 1.2.26): restart the idle time.
            self._last_activity = now
            return
        target = data.get("target_temp")
        signature = (data.get("power"), data.get("lifted"), None if target is None else round(target))
        # Off its base, or anything other than confirmed standby, counts as use.
        in_use = data.get("lifted") is not False or data.get("power") is not False
        if in_use or (self._signature is not None and signature != self._signature):
            self._last_activity = now
            if self.saved_clock_mode is not None:
                self._wake_requested = True
        self._signature = signature

        if self._busy:
            return
        clock_mode = data.get("clock_mode")
        if clock_mode is None:
            return
        first_reading, self._first_reading = self._first_reading, False
        allowed = self.enabled and in_window(dt_util.now().time(), self.start, self.end)

        if self.saved_clock_mode is not None:
            if clock_mode == 0:
                self._off_seen = True
            elif self._off_seen or first_reading:
                # Somebody switched the clock back on at the kettle: respect that.
                self._last_activity = now
                self._run(self._async_forget())
                return
            if self._wake_requested or not allowed:
                if self._due(self._wake_attempt, WAKE_RETRY_SECONDS):
                    self._run(self._async_wake())
            elif clock_mode != 0 and self._due(self._sleep_attempt, SLEEP_RETRY_SECONDS):
                self._run(self._async_sleep(self.saved_clock_mode))
            return

        idle = now - self._last_activity >= self.idle_minutes * 60
        if allowed and idle and clock_mode in (1, 2) and self._due(self._sleep_attempt, SLEEP_RETRY_SECONDS):
            self._run(self._async_sleep(clock_mode))

    @staticmethod
    def _due(attempt: float | None, interval: float) -> bool:
        return attempt is None or monotonic() - attempt >= interval

    def _run(self, coro) -> None:
        self._busy = True
        self._entry.async_create_background_task(
            self._coordinator.hass, self._async_run(coro), "fellow_stagg_energy_display"
        )

    async def _async_run(self, coro) -> None:
        try:
            await coro
        finally:
            self._busy = False
        # Not busy any more: this reading can already act on use seen during the write.
        await self._coordinator.async_request_refresh()

    async def _async_sleep(self, clock_mode: int) -> None:
        if self.saved_clock_mode is None:
            self.saved_clock_mode = clock_mode
            self._off_seen = False
            self._wake_requested = False
            await self._async_save()
        self._sleep_attempt = monotonic()
        if await self._async_write(0):
            _LOGGER.debug("Kettle unused; standby clock switched off")

    async def _async_wake(self) -> None:
        clock_mode = self.saved_clock_mode
        if clock_mode is None:
            return
        self._wake_attempt = monotonic()
        if await self._async_write(clock_mode):
            await self._async_forget()
            _LOGGER.debug("Standby clock restored")

    async def _async_write(self, clock_mode: int) -> bool:
        """Selecting a clock mode is idempotent, so a later repeat is harmless."""
        try:
            kettle, session = self._coordinator.kettle, self._coordinator.session
            await kettle.async_set_clock_mode(session, clock_mode)
            if (await kettle.async_read_preferences(session)).get("clock_mode") != clock_mode:
                raise ValueError("Clock mode not confirmed")
        except Exception as err:  # noqa: BLE001 - any transport may be offline; retried later
            _LOGGER.log(
                logging.DEBUG if self._failed else logging.WARNING,
                "Energy saving could not change the kettle clock (%s); trying again later", type(err).__name__,
            )
            self._failed = True
            return False
        self._failed = False
        return True
