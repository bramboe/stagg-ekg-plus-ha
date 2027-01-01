"""Recognising kettles on discovery (#14, #23, #27). No real network or BLE."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.fellow_stagg import config_flow
from custom_components.fellow_stagg.config_flow import (
    BLE_SERVICE_UUID,
    BLE_SERVICE_UUID_EKG_PRO,
    FellowStaggConfigFlow,
    _adv_ip,
    _entry_matches_ble,
    _entry_matches_kettle,
    _find_ble_address,
    _host_of,
    _is_kettle_advert,
)

KETTLE_NAME = "EKG-2d-aa-01"
KETTLE_ADDRESS = "24:DC:C3:2C:AA:01"
OTHER_ADDRESS = "30:C9:22:00:00:02"


def _entry(data=None, options=None, unique_id=None):
    return SimpleNamespace(data=data or {}, options=options or {}, unique_id=unique_id)


def test_host_of_ignores_scheme_slash_and_case():
    assert _host_of("http://192.168.1.50/") == "192.168.1.50"
    assert _host_of("192.168.1.50") == "192.168.1.50"
    assert _host_of("HTTP://Kettle.local:8080") == "kettle.local"
    assert _host_of(None) == ""


def test_rotated_address_matches_after_it_was_learned():
    entry = _entry({"ble_address": "AA:AA:AA:AA:AA:01", "ble_known_addresses": ["5C:1E:00:00:00:02"]})
    assert _entry_matches_ble(entry, "5c:1e:00:00:00:02", None)
    assert not _entry_matches_ble(entry, "5C:1E:00:00:00:03", None)


def test_ip_in_advert_matches_entry_base_url():
    entry = _entry({"base_url": "http://192.168.20.86"})
    assert _entry_matches_ble(entry, "11:22:33:44:55:66", None, adv_ip="192.168.20.86")
    assert not _entry_matches_ble(entry, "11:22:33:44:55:66", None, adv_ip="192.168.20.87")


def test_adv_ip_reads_manufacturer_data():
    info = SimpleNamespace(manufacturer_data={0x1234: b"ip=192.168.20.86;"})
    assert _adv_ip(info) == "192.168.20.86"
    assert _adv_ip(SimpleNamespace(manufacturer_data={})) is None


def test_url_add_finds_existing_entry_by_host_or_mac():
    by_url = _entry({"base_url": "http://192.168.1.50"}, unique_id="ble:aabbccddeeff")
    assert _entry_matches_kettle(by_url, "http://192.168.1.50/")
    assert not _entry_matches_kettle(by_url, "http://192.168.1.51")
    by_mac = _entry({"base_url": "http://old-ip", "mac": "aa:bb:cc:dd:ee:ff"})
    assert _entry_matches_kettle(by_mac, "http://new-ip", "AA:BB:CC:DD:EE:FF")


def _advert(address, name, uuids=(BLE_SERVICE_UUID,)):
    # Home Assistant uses the address as name when the advert has none.
    return SimpleNamespace(address=address, name=name or address, service_uuids=list(uuids), manufacturer_data={})


@pytest.mark.parametrize(("name", "uuids", "expected"), [
    (KETTLE_NAME, (BLE_SERVICE_UUID,), True),
    (KETTLE_NAME, (), True),
    (None, (BLE_SERVICE_UUID_EKG_PRO,), True),
    # Another ESP32 product with Espressif's example provisioning UUID.
    ("110059_0002", (BLE_SERVICE_UUID,), False),
    ("110059_0002", (), False),
    (None, (), False),
    # Nameless with only the generic UUID: could be either.
    (None, (BLE_SERVICE_UUID,), None),
])
def test_generic_provisioning_uuid_does_not_identify_a_kettle(name, uuids, expected):
    assert _is_kettle_advert(_advert(OTHER_ADDRESS, name, uuids)) is expected


def test_kettle_name_matches_wifi_mac_of_entry():
    entry = _entry({"base_url": "http://kettle.local", "mac": "24:dc:c3:2d:aa:01"})
    assert _entry_matches_ble(entry, KETTLE_ADDRESS, KETTLE_NAME)
    assert not _entry_matches_ble(entry, KETTLE_ADDRESS, "EKG-2d-aa-02")


def _discover(advert, entries=(), info=None):
    """Run the Bluetooth discovery step; returns (result, BLE read mock)."""
    flow = FellowStaggConfigFlow()
    flow.hass, flow.context, flow.flow_id, flow.handler = Mock(), {}, "flow", "fellow_stagg"
    read = AsyncMock(return_value=info)
    with (
        patch.object(config_flow, "_async_ble_kettle_info", read),
        patch.object(flow, "_async_current_entries", return_value=list(entries)),
        patch.object(flow, "_async_in_progress", return_value=[]),
        patch.object(flow, "async_set_unique_id", AsyncMock()),
        patch.object(flow, "_abort_if_unique_id_configured"),
        patch.object(flow, "async_step_user", AsyncMock(return_value="card")),
    ):
        result = asyncio.run(flow.async_step_bluetooth(advert))
    return (result if result == "card" else result["reason"]), read


CONFIGURED = SimpleNamespace(
    data={"base_url": "http://192.168.1.50", "device_name": KETTLE_NAME},
    options={"connection_mode": "auto", "ble_address": KETTLE_ADDRESS}, unique_id="http://192.168.1.50", source="user",
)


@pytest.mark.parametrize("entries", [(), (CONFIGURED,)])
def test_other_esp32_gets_no_card_and_no_connection(entries):
    result, read = _discover(_advert(OTHER_ADDRESS, "110059_0002"), entries)
    assert result == "invalid_discovery_info"
    read.assert_not_awaited()


@pytest.mark.parametrize("info", [None, {}])
def test_nameless_generic_advert_without_kettle_data_gets_no_card(info):
    assert _discover(_advert(OTHER_ADDRESS, None), (CONFIGURED,), info)[0] == "invalid_discovery_info"


def test_new_kettles_still_get_a_card():
    info = {"name": "EKG-2d-aa-99", "firmware": "1.2.26", "ip": "192.168.1.77", "mac": "24:dc:c3:2c:aa:99"}
    assert _discover(_advert(KETTLE_ADDRESS, KETTLE_NAME))[0] == "card"
    assert _discover(_advert(KETTLE_ADDRESS, None), (), info)[0] == "card"
    second = _advert("24:DC:C3:2C:AA:99", "EKG-2d-aa-99")
    assert _discover(second, (CONFIGURED,), info)[0] == "card"
    assert _discover(second, (CONFIGURED,), None)[0] == "card"


def test_wifi_setup_never_targets_another_device():
    """The Wi-Fi password is sent to this address."""
    entry = _entry({"base_url": "http://192.168.1.50"})
    other, kettle = _advert(OTHER_ADDRESS, "110059_0002"), _advert(KETTLE_ADDRESS, KETTLE_NAME)
    for visible, expected in (
        ([other], None), ([_advert(OTHER_ADDRESS, None)], None), ([other, kettle], KETTLE_ADDRESS),
    ):
        with patch.object(config_flow, "async_discovered_service_info", return_value=visible):
            assert _find_ble_address(Mock(), entry) == expected
