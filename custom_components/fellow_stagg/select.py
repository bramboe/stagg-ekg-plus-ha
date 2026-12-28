"""Select entities for Fellow Stagg EKG Pro (HTTP CLI)."""
from __future__ import annotations

import logging
from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import FellowStaggDataUpdateCoordinator
from .entity import FellowStaggConnectionMixin
from .const import DOMAIN, LANGUAGE_BY_INDEX, LANGUAGE_INDEX, LANGUAGE_OPTIONS

_LOGGER = logging.getLogger(__name__)

MODE_OPTIONS = ["off", "once", "daily"]
CLOCK_MODE_OPTIONS = ["off", "digital", "analog"]
UNIT_OPTIONS = ["Celsius", "Fahrenheit"]


HOLD_OPTIONS = ["Off", "15 min", "30 min", "45 min", "60 min"]


async def async_setup_entry(
  hass: HomeAssistant,
  entry: ConfigEntry,
  async_add_entities: AddEntitiesCallback,
) -> None:
  """Set up select entities."""
  coordinator: FellowStaggDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
  entities = [
    FellowStaggClockModeSelect(coordinator),
    FellowStaggTemperatureUnitSelect(coordinator),
    FellowStaggHoldDurationSelect(coordinator),
    FellowStaggLanguageSelect(coordinator),
  ]
  entities.insert(0, FellowStaggScheduleModeSelect(coordinator))
  async_add_entities(entities)


class FellowStaggScheduleModeSelect(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], SelectEntity):
  """Select for schedule mode (off/once/daily). Once/Daily are local until Apply; Off disables the plan immediately."""

  _attr_has_entity_name = True
  _attr_translation_key = "schedule_mode"
  _attr_options = MODE_OPTIONS
  _attr_should_poll = False

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_schedule_mode

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_schedule_mode"
    self._attr_device_info = coordinator.device_info

  @property
  def current_option(self) -> str | None:
    if self.coordinator.last_schedule_mode is not None:
      return self.coordinator.last_schedule_mode
    return (self.coordinator.data or {}).get("schedule_mode")

  async def async_select_option(self, option: str) -> None:
    """Off applies immediately; Once/Daily enable local editing until Apply."""
    option = option.lower()
    if option not in MODE_OPTIONS:
      raise ValueError(f"Invalid schedule mode {option}")
    if option == "off":
      await self.coordinator.async_disable_schedule()
    self.coordinator.last_schedule_mode = option
    from datetime import datetime
    self.coordinator._last_mode_change = datetime.now() if option != "off" else None
    self.coordinator.async_update_listeners()
    self.async_write_ha_state()


class FellowStaggClockModeSelect(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], SelectEntity):
  """Select for display clock mode (off/digital/analog)."""

  _attr_has_entity_name = True
  _attr_translation_key = "clock_mode"
  _attr_options = CLOCK_MODE_OPTIONS
  _attr_should_poll = False
  _attr_entity_category = EntityCategory.CONFIG

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_preferences

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_clock_mode"
    self._attr_device_info = coordinator.device_info

  @property
  def current_option(self) -> str | None:
    data = self.coordinator.data or {}
    mode = data.get("clock_mode")
    if mode == 0: return "off"
    if mode == 1: return "digital"
    if mode == 2: return "analog"
    return None

  async def async_select_option(self, option: str) -> None:
    opt = option.lower()
    if opt not in CLOCK_MODE_OPTIONS:
      raise ValueError(f"Invalid clock mode {option}")
    if opt == "off": value = 0
    elif opt == "digital": value = 1
    else: value = 2
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_set_clock_mode(self.coordinator.session, value)
    await self.coordinator.energy_display.async_clock_mode_chosen()
    await self.coordinator.async_request_refresh()


class FellowStaggTemperatureUnitSelect(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], SelectEntity):
  """Select for temperature units (Celsius/Fahrenheit)."""

  _attr_has_entity_name = True
  _attr_translation_key = "temperature_unit"
  _attr_options = UNIT_OPTIONS
  _attr_icon = "mdi:temperature-celsius"
  _attr_should_poll = False
  _attr_entity_category = EntityCategory.CONFIG

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_temp_unit_select"
    self._attr_device_info = coordinator.device_info

  @property
  def current_option(self) -> str | None:
    data = self.coordinator.data or {}
    unit = data.get("raw_units")
    if unit == "C": return "Celsius"
    if unit == "F": return "Fahrenheit"
    return None

  async def async_select_option(self, option: str) -> None:
    if option not in UNIT_OPTIONS:
      raise ValueError(f"Invalid temperature unit {option}")
    unit = "C" if option == "Celsius" else "F"
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_set_units(self.coordinator.session, unit)
    await self.coordinator.async_request_refresh()

class FellowStaggHoldDurationSelect(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], SelectEntity):
  """Select for hold duration (15/30/45/60 min)."""

  _attr_has_entity_name = True
  _attr_translation_key = "hold_duration"
  _attr_options = HOLD_OPTIONS
  _attr_icon = "mdi:timer-cog"
  _attr_should_poll = False
  _attr_entity_category = EntityCategory.CONFIG

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_preferences

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_hold_duration_select"
    self._attr_device_info = coordinator.device_info

  @property
  def current_option(self) -> str | None:
    data = self.coordinator.data or {}
    minutes = data.get("hold_minutes")
    if minutes == 0:
        return "Off"
    if minutes in (15, 30, 45, 60):
        return f"{minutes} min"
    return None

  async def async_select_option(self, option: str) -> None:
    if option not in HOLD_OPTIONS:
        raise ValueError(f"Invalid hold duration {option}")
    if option == "Off":
        minutes = 0
    else:
        minutes = int(option.split(" ")[0])
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_set_hold_duration(self.coordinator.session, minutes)
    await self.coordinator.async_request_refresh()


class FellowStaggLanguageSelect(FellowStaggConnectionMixin, CoordinatorEntity[FellowStaggDataUpdateCoordinator], SelectEntity):
  """Select for the kettle's display language (setsetting language 0..6)."""

  _attr_has_entity_name = True
  _attr_translation_key = "language"
  _attr_options = LANGUAGE_OPTIONS
  _attr_icon = "mdi:translate"
  _attr_should_poll = False
  _attr_entity_category = EntityCategory.CONFIG

  @property
  def available(self) -> bool:
    return super().available and self.coordinator.kettle.supports_preferences

  def __init__(self, coordinator: FellowStaggDataUpdateCoordinator) -> None:
    super().__init__(coordinator)
    self._attr_unique_id = f"{coordinator.unique_prefix}_language"
    self._attr_device_info = coordinator.device_info

  @property
  def current_option(self) -> str | None:
    index = (self.coordinator.data or {}).get("language")
    if index is None:
      return None
    return LANGUAGE_BY_INDEX.get(int(index))

  async def async_select_option(self, option: str) -> None:
    index = LANGUAGE_INDEX[option]
    self.coordinator.notify_command_sent()
    await self.coordinator.kettle.async_set_language(self.coordinator.session, index)
    await self.coordinator.async_request_refresh()
