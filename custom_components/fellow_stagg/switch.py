"""Switches for Fellow Stagg EKG Pro over HTTP CLI."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory, STATE_ON
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import FellowStaggDataUpdateCoordinator
from .entity import FellowStaggConnectionMixin
from .const import DOMAIN
from .energy_saving import MANAGED_KEYS, plan_enable, plan_restore

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
  hass: HomeAssistant,
  entry: ConfigEntry,
  async_add_entities: AddEntitiesCallback,
) -> None:
  """Set up Fellow Stagg switches based on a config entry."""
  coordinator: FellowStaggDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
  entities = [
    FellowStaggClockSyncSwitch(coordinator),
    FellowStaggPreBoilSwitch(coordinator),
    FellowStaggChimeSwitch(coordinator),
    FellowStaggEnergySavingSwitch(coordinator),
    # Block auto-update (otadis) works over Wi-Fi HTTP and the 1.2.26 BLE console, so it is
    # offered in every mode; its `available` reflects the live transport capability.
    FellowStaggBlockAutoUpdateSwitch(coordinator),
  ]
  if not coordinator.is_ble_only:
    # Firmware controls require HTTP.
    entities.append(FellowStaggRevertFirmwareUpdatesSwitch(coordinator))
  async_add_entities(entities)


class FellowStaggClockSyncSwitch(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], RestoreEntity, SwitchEntity):
  """Automatically correct clock drift. State survives HA restarts."""

  _attr_has_entity_name = True
  _attr_translation_key = "sync_clock"
  _attr_should_poll = False

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_clock_sync

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_sync_clock"
    self._attr_device_info = coordinator.device_info
    self._attr_entity_category = EntityCategory.CONFIG

  async def async_added_to_hass(self) -> None:
    await super().async_added_to_hass()
    last_state = await self.async_get_last_state()
    if last_state is not None:
      self.coordinator.sync_clock_enabled = last_state.state == STATE_ON

  @property
  def is_on(self) -> bool | None:
    return bool(self.coordinator.sync_clock_enabled)

  async def async_turn_on(self, **kwargs: Any) -> None:
    self.coordinator.sync_clock_enabled = True
    await self.coordinator.async_request_refresh()

  async def async_turn_off(self, **kwargs: Any) -> None:
    self.coordinator.sync_clock_enabled = False
    await self.coordinator.async_request_refresh()


class FellowStaggPreBoilSwitch(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], SwitchEntity):
  """Switch for pre-boil (boil setting: 0=off, 1=on)."""

  _attr_has_entity_name = True
  _attr_translation_key = "pre_boil"
  _attr_icon = "mdi:water-boiler"
  _attr_entity_category = EntityCategory.CONFIG

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_preferences

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_pre_boil"
    self._attr_device_info = coordinator.device_info

  @property
  def is_on(self) -> bool | None:
    if self.coordinator.data is None:
      return None
    value = self.coordinator.data.get("boil")
    return bool(value) if value is not None else None

  async def async_turn_on(self, **kwargs: Any) -> None:
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_set_boil(self.coordinator.session, True)
    await self.coordinator.async_request_refresh()

  async def async_turn_off(self, **kwargs: Any) -> None:
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_set_boil(self.coordinator.session, False)
    await self.coordinator.async_request_refresh()


class FellowStaggChimeSwitch(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], SwitchEntity):
  """Switch for the kettle's ready-chime (setsetting chime 0/1)."""

  _attr_has_entity_name = True
  _attr_translation_key = "chime"
  _attr_icon = "mdi:bell-ring"
  _attr_entity_category = EntityCategory.CONFIG

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_preferences

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_chime"
    self._attr_device_info = coordinator.device_info

  @property
  def is_on(self) -> bool | None:
    if self.coordinator.data is None:
      return None
    value = self.coordinator.data.get("chime")
    return bool(value) if value is not None else None

  async def async_turn_on(self, **kwargs: Any) -> None:
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_set_chime(self.coordinator.session, True)
    await self.coordinator.async_request_refresh()

  async def async_turn_off(self, **kwargs: Any) -> None:
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_set_chime(self.coordinator.session, False)
    await self.coordinator.async_request_refresh()


class FellowStaggRevertFirmwareUpdatesSwitch(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], RestoreEntity, SwitchEntity):
  """Pin the running OTA partition; if the kettle updates itself, switch it back.

  The kettle can't be told to skip updates (its update URL is a signed setting), but an update
  always lands in the partition it isn't running, so switching back keeps the pinned firmware.
  The coordinator does the reverting over the legacy HTTP CLI (with a cooldown and a daily limit).
  A router rule that blocks the kettle's internet is more reliable, but not every user can set one,
  so this is the in-integration update-block. State survives HA restarts.
  """

  _attr_has_entity_name = True
  _attr_translation_key = "revert_firmware_updates"
  _attr_icon = "mdi:lock"
  _attr_entity_category = EntityCategory.CONFIG
  _attr_should_poll = False

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_revert_firmware_updates"
    self._attr_device_info = coordinator.device_info

  async def async_added_to_hass(self) -> None:
    await super().async_added_to_hass()
    last_state = await self.async_get_last_state()
    if last_state is not None and last_state.state == STATE_ON:
      self.coordinator.guard_partition = last_state.attributes.get("pinned_partition") or None

  @property
  def is_on(self) -> bool | None:
    return self.coordinator.guard_partition is not None

  @property
  def extra_state_attributes(self) -> dict[str, Any] | None:
    pinned = self.coordinator.guard_partition
    slots = (self.coordinator.firmware or {}).get("slots") or {}
    return {
      **(super().extra_state_attributes or {}),
      "pinned_partition": pinned,
      "pinned_version": (slots.get(pinned) or {}).get("version") if pinned else None,
    }

  async def async_turn_on(self, **kwargs: Any) -> None:
    running = (self.coordinator.firmware or {}).get("running")
    if not running:
      raise HomeAssistantError("The kettle's firmware page hasn't been read yet; try again in a minute")
    self.coordinator.guard_partition = running
    self.async_write_ha_state()

  async def async_turn_off(self, **kwargs: Any) -> None:
    self.coordinator.guard_partition = None
    self.async_write_ha_state()


class FellowStaggBlockAutoUpdateSwitch(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], RestoreEntity, SwitchEntity):
  """Ask the kettle to stop checking Fellow for firmware updates (the `otadis` setting).

  This writes the setting behind the kettle's on-screen "Auto update" toggle, over the Wi-Fi HTTP
  CLI or the 1.2.26 Bluetooth console, whichever the entry uses. It is best effort: the kettle only
  passes the choice to Fellow's server on its next check and does not refuse an update locally, so
  Fellow can still push one. 1.2.x firmware returns no console output, so the value can't be read
  back — the switch stores the intent and survives HA restarts. It only affects firmware updates,
  not the usage metrics the kettle sends to Fellow (see README, Diagnostics and privacy). For a hard stop use Lock
  firmware or a router rule that blocks the kettle's internet. 1.2.x firmware only; older firmware
  has no such setting and ignores it.
  """

  _attr_has_entity_name = True
  _attr_translation_key = "block_auto_update"
  _attr_icon = "mdi:cloud-off-outline"
  _attr_entity_category = EntityCategory.CONFIG
  _attr_should_poll = False

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_block_auto_update"
    self._attr_device_info = coordinator.device_info
    self._blocked = False

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_block_auto_update

  async def async_added_to_hass(self) -> None:
    await super().async_added_to_hass()
    last_state = await self.async_get_last_state()
    if last_state is not None:
      self._blocked = last_state.state == STATE_ON

  @property
  def is_on(self) -> bool:
    return self._blocked

  async def async_turn_on(self, **kwargs: Any) -> None:
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_block_auto_update(self.coordinator.session, True)
    self._blocked = True
    self.async_write_ha_state()

  async def async_turn_off(self, **kwargs: Any) -> None:
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_block_auto_update(self.coordinator.session, False)
    self._blocked = False
    self.async_write_ha_state()


class FellowStaggEnergySavingSwitch(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], RestoreEntity, SwitchEntity):
  """Hold capped and pre-boil off (energy_saving.py), clock off while unused (energy_display.py).

  Turning it on remembers the previous values; turning it off puts them back, except for a
  setting the user changed in the meantime. The remembered values are kept in the state's
  attributes, so they survive HA restarts. Wi-Fi and Bluetooth are left alone, so the kettle
  stays controllable from Home Assistant.
  """

  _attr_has_entity_name = True
  _attr_translation_key = "energy_saving"
  _attr_icon = "mdi:leaf"
  _attr_entity_category = EntityCategory.CONFIG
  _attr_should_poll = False

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_energy_saving"
    self._attr_device_info = coordinator.device_info
    self._enabled = False
    self._saved: dict[str, Any] = {}
    self._preset_lock = asyncio.Lock()

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_preferences

  async def async_added_to_hass(self) -> None:
    await super().async_added_to_hass()
    last_state = await self.async_get_last_state()
    if last_state is not None and last_state.state == STATE_ON:
      self._enabled = True
      saved = last_state.attributes.get("saved_settings") or {}
      self._saved = {k: saved[k] for k in MANAGED_KEYS if k in saved}
      await self.coordinator.energy_display.async_adopt(saved.get("clock_mode"))
    # Evaluated once setup has finished; no kettle write happens here.
    self.coordinator.energy_display.enabled = self._enabled

  @property
  def is_on(self) -> bool:
    return self._enabled

  @property
  def extra_state_attributes(self) -> dict[str, Any]:
    return {**(super().extra_state_attributes or {}), "saved_settings": dict(self._saved),
            "clock_off": self.coordinator.energy_display.saved_clock_mode is not None}

  async def _async_write(self, changes: dict[str, Any]) -> None:
    kettle, session = self.coordinator.kettle, self.coordinator.session
    self.coordinator.notify_command_sent()
    for key, value in changes.items():
      try:
        if key == "hold_minutes":
          await kettle.async_set_hold_duration(session, int(value))
        elif key == "boil":
          await kettle.async_set_boil(session, bool(value))
        actual = await kettle.async_read_preferences(session)
        if actual.get(key) != value:
          raise ValueError("Setting not confirmed")
      except Exception as err:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="preset_failed",
                                 translation_placeholders={"setting": key}) from err

  async def _read(self):
    try:
      return await self.coordinator.kettle.async_read_preferences(self.coordinator.session)
    except Exception as err:
      raise HomeAssistantError(translation_domain=DOMAIN, translation_key="settings_missing") from err

  async def _restore(self):
    current = await self._read()
    if any(current.get(key) is None for key in self._saved):
      raise HomeAssistantError(translation_domain=DOMAIN, translation_key="settings_missing")
    await self._async_write(plan_restore(self._saved, current))
    self._saved, self._enabled = {}, False
    self.coordinator.energy_display.set_enabled(False)
    self.async_write_ha_state()

  async def async_turn_on(self, **kwargs: Any) -> None:
    async with self._preset_lock:
      if self._enabled:
        return
      writes, saved = plan_enable(await self._read())
      if not saved:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="settings_missing")
      self._saved, self._enabled = saved, True
      self.async_write_ha_state()
      try:
        await self._async_write(writes)
        self.coordinator.energy_display.set_enabled(True)
      except HomeAssistantError:
        # Restore only values that still match our preset. If offline, retain
        # the snapshot so turning the switch off later can finish recovery.
        await self._restore()
        raise
      finally:
        await self.coordinator.async_request_refresh()

  async def async_turn_off(self, **kwargs: Any) -> None:
    async with self._preset_lock:
      if not self._enabled:
        return
      try:
        await self._restore()
      finally:
        await self.coordinator.async_request_refresh()
