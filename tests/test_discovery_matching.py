"""Recognising an already-configured kettle on discovery (#14, #23). No real network or BLE."""
from types import SimpleNamespace

from custom_components.fellow_stagg.config_flow import (
    _adv_ip,
    _entry_matches_ble,
    _entry_matches_kettle,
    _host_of,
)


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
