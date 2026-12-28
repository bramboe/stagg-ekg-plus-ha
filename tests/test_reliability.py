"""Integration boundaries with simulated kettles. No real network or BLE."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.fellow_stagg import FellowStaggDataUpdateCoordinator as Coordinator
from custom_components.fellow_stagg.config_flow import FellowStaggOptionsFlowHandler
from custom_components.fellow_stagg.kettle_http import KettleHttpClient
from custom_components.fellow_stagg.protocol import UnsupportedCapability
from custom_components.fellow_stagg.switch import FellowStaggEnergySavingSwitch
from custom_components.fellow_stagg.transport import KettleTransport


@pytest.mark.parametrize("body", ["mode=S_NOWATER", "mode=S_FAULT", "mode=S_Off nw=1", "mode=S_Off tempr=nan"])
@pytest.mark.parametrize("before", [True, False])
def test_fault_never_starts_or_confirms_heat(body, before):
    client = KettleHttpClient("http://kettle")
    client._cli_command = AsyncMock(side_effect=[body] if before else ["mode=S_OFF", "", body])
    with pytest.raises(ValueError):
        asyncio.run(client.async_set_power(None, True))
    assert client._cli_command.await_count == (1 if before else 3)


def test_atomic_temperature_and_heat():
    k = KettleTransport("wifi", "http://kettle")
    k.http_backend = "legacy_cli"
    log = []

    async def setting(session, value):
        log.append(value)
        await asyncio.sleep(0)

    k.legacy.async_set_temperature = setting
    k.legacy.async_set_power = setting

    async def commands():
        await asyncio.gather(k.async_heat_to(None, 92.5), k.async_set_power(None, False))

    asyncio.run(commands())
    assert log == [92.5, True, False]


def test_wifi_only_native_rejects_heat_before_changing_target():
    k = KettleTransport("wifi", "http://kettle")
    k.http_backend = "native_http"
    k.native.async_set_temperature = AsyncMock()
    with pytest.raises(UnsupportedCapability):
        asyncio.run(k.async_heat_to(None, 92.5))
    k.native.async_set_temperature.assert_not_awaited()


def native():
    k = KettleTransport("wifi", "http://kettle")
    k.http_backend = "native_http"
    k.legacy = AsyncMock()
    k.legacy.async_get_partitions.return_value = {
        "running": "ota_1", "boot": "ota_0", "current_version": "1.2.26",
        "slots": {"ota_0": {"version": "old"}},
    }
    k.native = AsyncMock()
    return k


@pytest.mark.parametrize("power", [None, True])
@pytest.mark.parametrize("before", [True, False])
def test_guard_checks_standby_twice(power, before):
    k = native()
    states = [] if before else [{"power": False, "mode": "S_OFF"}]
    k.native.async_poll.side_effect = [*states, {"power": power, "mode": "S_OFF"}]
    with pytest.raises(UnsupportedCapability):
        asyncio.run(k.async_switch_firmware(None, "ota_0", "old", True))
    assert k.legacy.async_set_boot_partition.await_count == int(not before)
    k.legacy.async_reset.assert_not_awaited()


def test_disconnect_before_reset_does_not_count_as_reboot():
    k = native()
    k.native.async_poll.return_value = {"power": False, "mode": "S_OFF"}
    k.legacy.async_set_boot_partition.side_effect = aiohttp.ServerDisconnectedError()
    with pytest.raises(aiohttp.ServerDisconnectedError):
        asyncio.run(k.async_switch_firmware(None, "ota_0", "old", True))
    k.legacy.async_reset.assert_not_awaited()


def test_guard_waits_for_matching_version_and_slot():
    c = SimpleNamespace(guard_partition="ota_0", _pending_revert=("ota_0", "old", float("inf")),
                        firmware={"running": "ota_0", "current_version": "wrong"},
                        _entry_id="test", hass=Mock(), kettle=native())
    with patch("custom_components.fellow_stagg.persistent_notification.async_create") as notify:
        asyncio.run(Coordinator._maybe_revert_firmware(c, {}))
        notify.assert_not_called()
        c.firmware["current_version"] = "old"
        asyncio.run(Coordinator._maybe_revert_firmware(c, {}))
        notify.assert_called_once()
        assert c._pending_revert is None


def energy():
    k = AsyncMock()
    c = SimpleNamespace(kettle=k, session=None, unique_prefix="test", device_info={},
                        notify_command_sent=Mock(), async_request_refresh=AsyncMock(), energy_display=Mock())
    switch = FellowStaggEnergySavingSwitch(c)
    switch.async_write_ha_state = Mock()
    return switch, k


def test_incomplete_restore_keeps_backup():
    switch, k = energy()
    switch._saved, switch._enabled = {"hold_minutes": 60}, True
    k.async_read_preferences.return_value = {}
    with pytest.raises(HomeAssistantError):
        asyncio.run(switch.async_turn_off())
    assert switch.is_on and switch._saved == {"hold_minutes": 60}
    k.async_read_preferences.side_effect = [{"hold_minutes": 15}, {"hold_minutes": 60}]
    asyncio.run(switch.async_turn_off())
    assert not switch.is_on and not switch._saved


def test_failed_second_write_restores_first():
    switch, k = energy()
    start = {"hold_minutes": 60, "boil": True}
    partial = {**start, "hold_minutes": 15}
    k.async_read_preferences.side_effect = [start, partial, partial, partial, start]
    with pytest.raises(HomeAssistantError):
        asyncio.run(switch.async_turn_on())
    assert [call.args[1] for call in k.async_set_hold_duration.await_args_list] == [15, 60]
    assert not switch.is_on
    switch.coordinator.energy_display.set_enabled.assert_called_once_with(False)


def test_preset_flow_keeps_connection_options():
    flow = FellowStaggOptionsFlowHandler(SimpleNamespace(options={"connection_mode": "auto"}))
    flow.async_create_entry = Mock()
    asyncio.run(flow.async_step_presets({"green_tea": 79.5}))
    assert flow.async_create_entry.call_args.kwargs["data"] == {
        "brew_presets": {"green_tea": 79.5}, "connection_mode": "auto"
    }


def test_hold_estimate_only_after_observed_transition():
    c = SimpleNamespace(kettle=native(), _eta_context=None, _temp_samples=[])
    hold = {"power": True, "hold": True, "hold_minutes": 15, "backend": "ble"}
    with patch("custom_components.fellow_stagg.monotonic", side_effect=[1, 10, 11, 80, 90]):
        Coordinator._enrich_eta(c, hold)
        assert "hold_elapsed_minutes" not in hold
        Coordinator._enrich_eta(c, {**hold, "hold": False})
        Coordinator._enrich_eta(c, hold)
        assert hold["hold_elapsed_minutes"] == 0
        Coordinator._enrich_eta(c, hold)
        assert hold["hold_elapsed_minutes"] == 1
        other = {"power": True, "hold": True, "hold_minutes": 15, "backend": "legacy_cli"}
        Coordinator._enrich_eta(c, other)
        assert "hold_elapsed_minutes" not in other


def test_wifi_freshness():
    k = native()
    k._http_data = {"power": False}
    k._http_at = 100
    with patch("custom_components.fellow_stagg.transport.monotonic", side_effect=[110, 150, 195, 290]):
        assert k.wifi_status == "connected"
        k._http_retry_at = 160
        assert k.wifi_status == "retrying"
        assert k.wifi_status == "stale"
        assert k.wifi_status == "disconnected"
