"""Config flow for Fellow Stagg HTTP CLI integration.

Discovery supports two paths so the kettle can be added either way:

  Option 1 — BLE: When Home Assistant's Bluetooth adapter sees the kettle (name EKG* or our
  service UUID), we discover it and fetch its WiFi IP over BLE (GATT or manufacturer data),
  then show it in Discovered so the user can add it with one click.

  Option 2 — Network: When the kettle is on the network, we can see it by (a) zeroconf/mDNS
  if it advertises _http._tcp.local., or (b) a local subnet scan when the user opens Add
  Integration (we probe for the kettle's HTTP CLI and create a discovery entry so it
  appears in Discovered). The user can also enter the kettle URL manually.
"""
from __future__ import annotations

import asyncio
import logging
import re
import socket
from ipaddress import ip_address
from time import monotonic
from typing import Any
from urllib.parse import urlparse

_LOGGER = logging.getLogger(__name__)

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_ZEROCONF
from homeassistant.components import bluetooth, network
from homeassistant.components.bluetooth import (
    async_discovered_service_info,
)
from homeassistant.components import persistent_notification
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    FileSelector, FileSelectorConfig, NumberSelector, NumberSelectorConfig, NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    BREW_PRESETS_C,
    DOMAIN,
    LANGUAGE_INDEX,
    LANGUAGE_OPTIONS,
    MAX_ALTITUDE_M,
    MIN_ALTITUDE_M,
    OPT_POLLING_INTERVAL,
    OPT_POLLING_INTERVAL_COUNTDOWN,
    OPT_SHARE_FELLOW_DATA,
    SHARE_FELLOW_DATA_DEFAULT,
    POLLING_INTERVAL_COUNTDOWN_SECONDS,
    POLLING_INTERVAL_SECONDS,
)
from .ble_provisioning import (
    ProvisioningError,
    async_provision_wifi,
    async_read_kettle_info,
    async_scan_wifi,
)
from .kettle_http import KettleHttpClient, FirmwareImageError, MAX_FIRMWARE_SIZE, parse_esp_app_image
from .native_http import NativeHttpClient
from .factory_reset import RESET_SETUP_PENDING, async_beep, async_factory_reset
from .post_reset_setup import async_apply_guide, async_apply_settings, async_play_tune

# Post-reset starter settings: form option lists and the HA-config auto-fill mapping.
CLOCK_MODE_CHOICES = ["off", "digital", "analog"]  # B5 clock_mode index == position
HOLD_MINUTE_CHOICES = [0, 15, 30, 45, 60]
# Home Assistant UI language -> kettle display-language slug (unknown -> english).
HA_LANGUAGE_TO_KETTLE = {
    "en": "english", "fr": "french", "es": "spanish", "ko": "korean", "ja": "japanese",
    "zh-hans": "chinese_simplified", "zh": "chinese_simplified", "zh-hant": "chinese_traditional",
}

# BLE local_name prefixes that identify a Stagg kettle (must match manifest bluetooth matchers)
# EKG is the canonical prefix for Fellow Stagg EKG Pro; name always starts with EKG
BLE_NAME_PREFIXES = ("ekg", "stagg", "fellow")
# Stagg EKG Pro service UUIDs (advertised by kettle); match so discovery picks it up
BLE_SERVICE_UUID = "021a9004-0382-4aea-bff4-6b3f1c5adfb4"
BLE_SERVICE_UUID_EKG_PRO = "7aebf330-6cb1-46e4-b23b-7cc2262c605e"

# The kettle's GATT characteristics (IP, name, MAC, Wi-Fi setup) live in ble_provisioning.py.

# IPv4 pattern for matching IP from BLE characteristic or manufacturer data
_IPV4_RE = re.compile(r"\b(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b")

# CLI response must contain these to be recognized as our kettle
CLI_FINGERPRINT = ("mode=", "tempr")
CLI_PROBE_PATH = "/cli"
CLI_PROBE_CMD = "state"
CLI_PROBE_TIMEOUT = 6


def _is_stagg_ble_device(name: str | None) -> bool:
    """Return True if the BLE device name matches a Stagg kettle (Stagg*, EKG*, Fellow*)."""
    if not name or not isinstance(name, str):
        return False
    n = name.strip().lower()
    return any(p in n for p in BLE_NAME_PREFIXES)


def _has_stagg_service(info: Any) -> bool:
    """Return True if device advertises a Stagg kettle service UUID (legacy or EKG Pro primary)."""
    uuids = getattr(info, "service_uuids", None) if not isinstance(info, dict) else info.get("service_uuids")
    if not uuids:
        return False
    want_list = (BLE_SERVICE_UUID, BLE_SERVICE_UUID_EKG_PRO)
    for u in uuids:
        if not u:
            continue
        u_str = (u.lower() if isinstance(u, str) else str(u).lower()).replace("-", "")
        for want in want_list:
            if u_str == want.lower().replace("-", ""):
                return True
    return False


def _is_kettle_advert(info: Any) -> bool | None:
    """True for a kettle, False for another device, None when the advert cannot tell.

    021a9004-… is Espressif's example provisioning UUID, which other ESP32 products
    advertise too, so on its own it does not identify a kettle (#27). A kettle is
    named EKG-xx-xx-xx or advertises Fellow's own service.
    """
    get = info.get if isinstance(info, dict) else lambda key: getattr(info, key, None)
    name = (get("name") or "").strip()
    if _is_stagg_ble_device(name):
        return True
    if BLE_SERVICE_UUID_EKG_PRO in {str(u).lower() for u in get("service_uuids") or ()}:
        return True
    if name and _normalize_ble_address(name) != _normalize_ble_address(get("address")):
        return False
    return None if _has_stagg_service(info) else False


def _normalize_ble_address(addr: str | None) -> str:
    """Normalize BLE address for comparison (UUID-style or MAC-style)."""
    if not addr or not isinstance(addr, str):
        return ""
    return addr.strip().lower().replace("-", "").replace(":", "")


def _ble_mac_candidates(wifi_mac: str | None) -> set[str]:
    """BLE addresses an ESP32 kettle may advertise from, given its Wi-Fi MAC.

    The ESP32 derives its Bluetooth MAC from the base MAC (Wi-Fi station MAC + 2
    by default; +1 on some builds), so a Wi-Fi MAC identifies the BLE address too.
    """
    norm = _normalize_ble_address(wifi_mac)
    if len(norm) != 12:
        return set()
    try:
        value = int(norm, 16)
    except ValueError:
        return set()
    return {f"{(value + d) & 0xFFFFFFFFFFFF:012x}" for d in (0, 1, 2)}


def _host_of(url: str | None) -> str:
    """Lower-cased host of a kettle URL ('' if none)."""
    if not url or not isinstance(url, str):
        return ""
    u = url.strip()
    if "://" not in u:
        u = f"http://{u}"
    try:
        return (urlparse(u).hostname or "").lower()
    except ValueError:
        return ""


def _adv_ip(info: Any) -> str | None:
    """IPv4 address the kettle puts in its BLE manufacturer data, if any."""
    mfr = getattr(info, "manufacturer_data", None) if not isinstance(info, dict) else info.get("manufacturer_data")
    for data in (mfr or {}).values():
        if isinstance(data, (bytes, bytearray)):
            ip = _extract_ip_from_data(bytes(data))
            if ip:
                return ip
    return None


def _entry_matches_kettle(entry: Any, base_url: str | None = None, mac: str | None = None) -> bool:
    """True when an existing entry already controls the kettle at base_url / with this Wi-Fi MAC (#23)."""
    data = entry.data or {}
    host = _host_of(base_url)
    if host and host in (_host_of(data.get("base_url")), _host_of(str(entry.unique_id or ""))):
        return True
    norm_mac = _normalize_ble_address(mac)
    return bool(norm_mac) and norm_mac == _normalize_ble_address(data.get("mac"))


def _entry_matches_ble(
    entry: Any, address: str | None, name: str | None, adv_ip: str | None = None
) -> bool:
    """True when a BLE advertisement belongs to the kettle of an existing entry (#14, #23)."""
    options = entry.options or {}
    data = entry.data or {}
    addr = _normalize_ble_address(address)
    if addr and addr == _normalize_ble_address(options.get("ble_address") or data.get("ble_address")):
        return True
    # Addresses this kettle was seen advertising from before (it rotates them, #23).
    if addr and addr in {_normalize_ble_address(a) for a in data.get("ble_known_addresses") or ()}:
        return True
    if addr and addr in _ble_mac_candidates(data.get("mac")):
        return True
    if adv_ip and _host_of(data.get("base_url")) == adv_ip:
        return True
    unique_id = str(entry.unique_id or "")
    if addr and unique_id.startswith("ble:") and _normalize_ble_address(unique_id[4:]) == addr:
        return True
    adv_name = (name or "").strip().lower()
    # EKG-xx-xx-xx holds the last three octets of the Wi-Fi MAC.
    suffix = re.fullmatch(r"ekg-([0-9a-f]{2})-([0-9a-f]{2})-([0-9a-f]{2})", adv_name)
    mac = _normalize_ble_address(data.get("mac"))
    if suffix and len(mac) == 12 and mac.endswith("".join(suffix.groups())):
        return True
    if adv_name:
        for key in ("ble_name", "device_name"):
            if (data.get(key) or "").strip().lower() == adv_name:
                return True
    return False


def _build_base_url(host: str, port: int | None) -> str:
    """Build http base URL from host and port."""
    host = (host or "").strip()
    if not host:
        return ""
    if port and port != 80:
        return f"http://{host}:{port}"
    return f"http://{host}"


def _norm_url(u: str | None) -> str:
    """Normalize URL for comparison (strip, no trailing slash, lowercased)."""
    if not u or not isinstance(u, str):
        return ""
    return (u.strip().rstrip("/") or "").lower()


async def _resolve_host_to_ip(hass: Any, host: str | None) -> str | None:
    """Resolve host to IPv4 address; return host if already an IPv4, else None on failure."""
    if not host or not isinstance(host, str):
        return None
    host = host.strip()
    if not host:
        return None
    if _IPV4_RE.fullmatch(host):
        return host

    def _resolve() -> str | None:
        try:
            for _family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(
                host, None, socket.AF_INET
            ):
                if sockaddr and len(sockaddr) >= 1:
                    return str(sockaddr[0])
        except (socket.gaierror, OSError):
            pass
        return None

    return await asyncio.to_thread(_resolve)


def _bluetooth_schema(default_suggested: str, default_url: str) -> vol.Schema:
    """Schema for BLE discovery step: action (Add/Ignore) + base_url."""
    default = default_url.strip() or default_suggested
    return vol.Schema({
        vol.Required("action", default="add"): SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(value="add", label="Add this device"),
                    SelectOptionDict(value="ignore", label="Ignore"),
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )
        ),
        vol.Required("base_url", default=default): str,
    })


def _looks_like_kettle_cli(body: str) -> bool:
    """Return True if the response looks like our kettle's CLI (state) output."""
    if not body or not isinstance(body, str):
        return False
    body_lower = body.lower()
    return all(mark in body_lower for mark in CLI_FINGERPRINT)


async def _probe_kettle(session: Any, base_url: str) -> bool:
    """Detect native HTTP or legacy CLI using read-only probes."""
    try:
        client = KettleHttpClient(base_url)
        data = await client.async_poll(session)
        if data.get("mode") and not data.get("cli_muted"):
            return True
    except Exception:
        pass
    try:
        client = KettleHttpClient(base_url)
        await NativeHttpClient(client.root_url).async_poll(session)
        return True
    except Exception:
        return False


# Subnets to scan when kettle is on network but not discovered via mDNS (common home ranges)
# 192.168.86 is common (e.g. Google WiFi); .2 and .0 are frequent alternatives
_SCAN_SUBNETS = (
    "192.168.1", "192.168.0", "192.168.2", "192.168.86",
    "10.0.0", "10.0.1", "172.16.0", "172.17.0",
)
_SCAN_TIMEOUT = 2.5
_SCAN_CONCURRENCY = 25


async def _get_local_subnet_prefixes(hass: Any) -> list[str]:
    """Return local /24 subnet prefixes from enabled adapters (e.g. ['192.168.86'])."""
    prefixes: list[str] = []
    try:
        adapters = await network.async_get_adapters(hass)
        for adapter in adapters:
            if adapter.get("enabled") is False:
                continue
            for ip_info in adapter.get("ipv4", []) or []:
                addr = ip_info.get("address")
                if not addr:
                    continue
                try:
                    ip_obj = ip_address(addr)
                except ValueError:
                    continue
                if not ip_obj.is_private:
                    continue
                parts = addr.split(".")
                if len(parts) != 4:
                    continue
                # Scan /24 only to avoid huge scans on /16 or /8 networks.
                prefixes.append(f"{parts[0]}.{parts[1]}.{parts[2]}")
    except Exception:
        prefixes = []
    # Fallback: best-effort local IP via socket if adapters are unavailable
    if not prefixes:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(0.5)
                s.connect(("8.8.8.8", 80))
                local_ip = s.getsockname()[0]
            if local_ip:
                parts = local_ip.split(".")
                if len(parts) == 4:
                    prefixes.append(f"{parts[0]}.{parts[1]}.{parts[2]}")
        except OSError:
            pass
    # Deduplicate, preserve order
    seen: set[str] = set()
    unique: list[str] = []
    for p in prefixes:
        if p not in seen:
            unique.append(p)
            seen.add(p)
    return unique


async def _scan_network_for_kettles(hass: Any, session: Any) -> list[str]:
    """Probe common private IP ranges for Fellow Stagg CLI; return list of base_urls.
    Scans the host's own subnet first (if detectable), then static list of common subnets.
    """
    found: list[str] = []
    sem = asyncio.Semaphore(_SCAN_CONCURRENCY)

    async def probe_one(ip: str) -> str | None:
        async with sem:
            url = f"http://{ip}{CLI_PROBE_PATH}?cmd={CLI_PROBE_CMD}"
            try:
                async with session.get(url, timeout=_SCAN_TIMEOUT) as resp:
                    if resp.status != 200:
                        return None
                    text = await resp.text()
                    return f"http://{ip}" if _looks_like_kettle_cli(text) else None
            except Exception:
                return None

    # Scan host's subnet first so same-network kettles are found quickly
    prefixes: list[str] = []
    local_prefixes = await _get_local_subnet_prefixes(hass)
    for p in local_prefixes:
        if p not in _SCAN_SUBNETS:
            prefixes.append(p)
    prefixes.extend(_SCAN_SUBNETS)

    tasks = []
    for prefix in prefixes:
        for i in range(1, 255):
            ip = f"{prefix}.{i}"
            tasks.append(probe_one(ip))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for r in results:
        if isinstance(r, str) and r:
            found.append(r)
    return sorted(found)


async def _scan_local_subnet_for_kettles(hass: Any, session: Any) -> list[str]:
    """Probe only the host's subnet for Fellow Stagg CLI; return list of base_urls. Fast path for discovery."""
    prefixes = await _get_local_subnet_prefixes(hass)
    if not prefixes:
        return []
    # Scan each local /24 (deduped) until we find at least one kettle
    found: list[str] = []
    for prefix in prefixes:
        found = await _scan_subnet_for_kettles(session, prefix)
        if found:
            return found
    return []


async def _scan_subnet_for_kettles(session: Any, prefix: str, timeout: float = 1.8) -> list[str]:
    """Probe one subnet (prefix.1 .. prefix.254) for Fellow Stagg CLI; return list of base_urls."""
    found: list[str] = []
    sem = asyncio.Semaphore(_SCAN_CONCURRENCY)

    async def probe_one(ip: str) -> str | None:
        async with sem:
            url = f"http://{ip}{CLI_PROBE_PATH}?cmd={CLI_PROBE_CMD}"
            try:
                async with session.get(url, timeout=timeout) as resp:
                    if resp.status != 200:
                        return None
                    text = await resp.text()
                    return f"http://{ip}" if _looks_like_kettle_cli(text) else None
            except Exception:
                return None

    tasks = [probe_one(f"{prefix}.{i}") for i in range(1, 255)]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for r in results:
        if isinstance(r, str) and r:
            found.append(r)
    return sorted(found)


async def trigger_network_discovery(hass: Any) -> None:
    """Option 2 (network): scan for kettles and create discovery flows so they appear in Discovered.
    Called once after HA started. Scans local subnet first; if none detected (e.g. Docker), scans common subnets.
    """
    try:
        session = async_get_clientsession(hass)
        local_prefixes = await _get_local_subnet_prefixes(hass)
        found_urls: list[str] = []
        if local_prefixes:
            _LOGGER.info(
                "Fellow Stagg: scanning local subnets %s for kettles",
                ", ".join(f"{p}.x" for p in local_prefixes),
            )
            for p in local_prefixes:
                found_urls = await _scan_subnet_for_kettles(session, p)
                if found_urls:
                    break
        if not found_urls and not local_prefixes:
            _LOGGER.info("Fellow Stagg: local subnets not detected, scanning common subnets")
            for p in ("192.168.1", "192.168.0", "10.0.0"):
                found_urls = await _scan_subnet_for_kettles(session, p)
                if found_urls:
                    break
        if found_urls:
            _LOGGER.info("Fellow Stagg: found %s kettle(s) on network", len(found_urls))
        if not found_urls and local_prefixes:
            _LOGGER.debug(
                "Fellow Stagg: no kettle found on local subnets %s",
                ", ".join(f"{p}.x" for p in local_prefixes),
            )
        existing_urls = {
            _norm_url(e.data.get("base_url"))
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.source != SOURCE_IGNORE and e.data.get("base_url")
        }
        for base_url in found_urls:
            if _norm_url(base_url) in existing_urls:
                continue
            try:
                parsed = urlparse(base_url)
                host = (parsed.hostname or base_url.replace("http://", "").split("/")[0].split(":")[0] or "").strip()
                if host:
                    hass.config_entries.flow.async_init(
                        DOMAIN,
                        context={"source": SOURCE_ZEROCONF},
                        data={"host": host, "port": parsed.port or 80},
                    )
                    _LOGGER.info("Fellow Stagg: discovered kettle at %s, added to Discovered", base_url)
            except Exception as e:
                _LOGGER.warning("Fellow Stagg: failed to create discovery for %s: %s", base_url, e)
    except Exception as e:
        _LOGGER.warning("Fellow Stagg: network discovery scan failed: %s", e)


def _extract_ip_from_data(data: bytes) -> str | None:
    """Try to find an IPv4 address in raw bytes (e.g. manufacturer data or GATT value)."""
    if not data:
        return None
    try:
        text = data.decode("utf-8", errors="replace")
        m = _IPV4_RE.search(text)
        if m:
            return m.group(0)
    except Exception:
        pass
    try:
        text = data.decode("ascii", errors="replace")
        m = _IPV4_RE.search(text)
        if m:
            return m.group(0)
    except Exception:
        pass
    return None


async def _async_ble_connect(hass: Any, address: str) -> Any:
    """Open a GATT connection to the kettle (through a proxy if needed); None if unreachable."""
    ble_device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if not ble_device:
        return None
    from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

    return await establish_connection(
        BleakClientWithServiceCache,
        ble_device,
        ble_device.name or address,
        timeout=15.0,
    )


async def _async_ble_confirm_beep(hass: Any, address: str, count: int = 2) -> None:
    """Beep the kettle over BLE to signal a completed action. Best-effort."""
    client = None
    try:
        client = await _async_ble_connect(hass, address)
        if client is not None:
            await async_beep(client, count)
    except Exception:  # noqa: BLE001 - beeping is cosmetic
        pass
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass


async def _async_ble_kettle_info(hass: Any, address: str) -> dict[str, Any] | None:
    """Read IP, SSID, name, MAC and firmware from the kettle over BLE (read-only)."""
    client = None
    try:
        client = await _async_ble_connect(hass, address)
        if client is None:
            return None
        return await async_read_kettle_info(client)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Fellow Stagg: reading kettle info over BLE failed: %s", err)
        return None
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass


async def _async_ble_wifi_setup(
    hass: Any, address: str, ssid: str, password: str
) -> dict[str, Any]:
    """Put the kettle on a Wi-Fi network over BLE; returns the kettle info incl. its new IP."""
    client = await _async_ble_connect(hass, address)
    if client is None:
        raise ProvisioningError("ble_unreachable")
    try:
        status = await async_provision_wifi(client, ssid, password)
        info = await async_read_kettle_info(client)
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
    info["ip"] = status.ip
    info["ssid"] = status.ssid or ssid
    return info


async def _async_ble_wifi_setup_released(
    hass: Any, entry_id: str, address: str, ssid: str, password: str
) -> dict[str, Any]:
    """Provision Wi-Fi over BLE after releasing the integration's own BLE link.

    The coordinator holds the kettle's single BLE connection (and reconnects on drop), so a fresh
    provisioning connection can't be opened while the entry is loaded — the connect just fails with
    "could not connect over Bluetooth" even though the kettle is plainly reachable. Unload the entry
    first to drop the GATT link and stop reconnects, then connect (retrying while the kettle
    re-advertises as connectable, like the factory-reset path), provision, and read back the new
    address. The caller reloads the entry afterwards to restore normal operation.
    """
    await hass.config_entries.async_unload(entry_id)
    client = None
    try:
        deadline = monotonic() + 45
        while client is None and monotonic() < deadline:
            try:
                client = await _async_ble_connect(hass, address)
            except Exception as err:  # noqa: BLE001 - busy proxy slot / transient; retry in-window
                _LOGGER.debug("Fellow Stagg: Wi-Fi setup connect attempt failed, retrying: %s", err)
                client = None
            if client is None:
                await asyncio.sleep(3)
        if client is None:
            raise ProvisioningError("ble_unreachable")
        status = await async_provision_wifi(client, ssid, password)
        info = await async_read_kettle_info(client)
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
    info["ip"] = status.ip
    info["ssid"] = status.ssid or ssid
    return info


async def _async_ble_scan_wifi(hass: Any, address: str) -> list[str]:
    """Scan for Wi-Fi networks over BLE; returns [] when the kettle can't be scanned."""
    client = await _async_ble_connect(hass, address)
    if client is None:
        return []
    try:
        return await async_scan_wifi(client)
    except Exception as err:  # noqa: BLE001 - any failure falls back to manual SSID entry
        _LOGGER.debug("Fellow Stagg: Wi-Fi scan over BLE failed: %s", err)
        return []
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass


def _find_ble_address(hass: Any, entry: config_entries.ConfigEntry) -> str | None:
    """BLE address of an entry's kettle: stored at setup, else a visible EKG-* by device name."""
    if address := (entry.data or {}).get("ble_address"):
        return address
    device_name = ((entry.data or {}).get("device_name") or "").lower()
    # Wi-Fi credentials are sent to this address: only accept a positively identified kettle.
    candidates = [
        info for info in async_discovered_service_info(hass, connectable=True)
        if _is_kettle_advert(info) is True
    ]
    for info in candidates:
        if device_name and (info.name or "").lower() == device_name:
            return info.address
    return candidates[0].address if len(candidates) == 1 else None


def _wifi_setup_schema(ssid: str = "", ssids: list[str] | None = None) -> vol.Schema:
    if ssids:
        ssid_field: Any = SelectSelector(
            SelectSelectorConfig(
                options=[SelectOptionDict(value=s, label=s) for s in ssids],
                mode=SelectSelectorMode.DROPDOWN,
                custom_value=True,
                sort=False,
            )
        )
    else:
        ssid_field = str
    schema: dict[Any, Any] = {
        vol.Required("ssid", default=ssid): ssid_field,
        vol.Optional("password", default=""): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
    if not ssids:
        # Scanning is opt-in: the kettle's firmware restores its previous Wi-Fi after a scan, so
        # provisioning in that same setup session reverts. Typing the SSID avoids that; leave this
        # off unless you need the network list. Submit with this ticked and no name to scan.
        schema[vol.Optional("scan_networks", default=False)] = bool
    return vol.Schema(schema)


class _WifiSetupMixin:
    """Shared Wi-Fi setup steps for the config flow and the options flow.

    The using class sets self._wifi_address and implements _async_wifi_setup_done(info).
    """

    _wifi_address: str | None = None
    _wifi_task: asyncio.Task | None = None
    _wifi_input: dict[str, Any] | None = None
    _wifi_error: str | None = None
    _wifi_info: dict[str, Any] | None = None
    _wifi_scan_task: asyncio.Task | None = None
    _wifi_scan_ssids: list[str] | None = None

    async def async_step_wifi_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask for the network; the kettle has to be in Wi-Fi setup mode.

        Typing the SSID is the default and the reliable path: the firmware restores its previous
        Wi-Fi after a BLE scan, so a scanned setup session reverts. Scanning is opt-in.
        """
        if user_input is not None:
            if user_input.get("scan_networks") and not user_input.get("ssid"):
                # Opt-in scan: fetch the kettle's visible networks, then re-show the form.
                return await self.async_step_wifi_scan()
            self._wifi_input = user_input
            self._wifi_task = None
            return await self.async_step_wifi_connecting()
        errors = {"base": self._wifi_error} if self._wifi_error else {}
        self._wifi_error = None
        default_ssid = (self._wifi_input or {}).get("ssid", "")
        return self.async_show_form(
            step_id="wifi_setup",
            data_schema=_wifi_setup_schema(default_ssid, self._wifi_scan_ssids),
            errors=errors,
        )

    async def async_step_wifi_scan(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Scan for Wi-Fi networks over BLE (progress), then show the setup form."""
        if self._wifi_scan_task is None:
            self._wifi_scan_task = self.hass.async_create_task(
                _async_ble_scan_wifi(self.hass, self._wifi_address)
            )
        if not self._wifi_scan_task.done():
            return self.async_show_progress(
                step_id="wifi_scan",
                progress_action="wifi_scan",
                progress_task=self._wifi_scan_task,
            )
        try:
            self._wifi_scan_ssids = self._wifi_scan_task.result()
        except Exception:  # noqa: BLE001 - never block setup on a failed scan
            self._wifi_scan_ssids = []
        self._wifi_scan_task = None
        return self.async_show_progress_done(next_step_id="wifi_setup")

    async def async_step_wifi_connecting(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if self._wifi_task is None:
            self._wifi_task = self.hass.async_create_task(
                _async_ble_wifi_setup(
                    self.hass,
                    self._wifi_address,
                    self._wifi_input["ssid"],
                    self._wifi_input.get("password") or "",
                )
            )
        if not self._wifi_task.done():
            return self.async_show_progress(
                step_id="wifi_connecting",
                progress_action="wifi_connecting",
                progress_task=self._wifi_task,
                description_placeholders={"ssid": self._wifi_input["ssid"]},
            )
        try:
            self._wifi_info = self._wifi_task.result()
        except ProvisioningError as err:
            _LOGGER.warning("Fellow Stagg Wi-Fi setup failed: %s (%s)", err.reason, err)
            self._wifi_error = err.reason
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Fellow Stagg Wi-Fi setup failed")
            self._wifi_error = "ble_unreachable"
        self._wifi_task = None
        return self.async_show_progress_done(
            next_step_id="wifi_setup" if self._wifi_error else "wifi_finish"
        )

    async def async_step_wifi_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return await self._async_wifi_setup_done(self._wifi_info or {})


def _options_schema(entry: config_entries.ConfigEntry) -> vol.Schema:
    """Build options schema with current values as defaults."""
    options = entry.options or {}
    return vol.Schema(
        {
            vol.Required(
                OPT_POLLING_INTERVAL,
                default=options.get(OPT_POLLING_INTERVAL, POLLING_INTERVAL_SECONDS),
            ): vol.All(vol.Coerce(int), vol.Range(min=3, max=120)),
            vol.Required(
                OPT_POLLING_INTERVAL_COUNTDOWN,
                default=options.get(
                    OPT_POLLING_INTERVAL_COUNTDOWN, POLLING_INTERVAL_COUNTDOWN_SECONDS
                ),
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=15)),
            vol.Required(
                OPT_SHARE_FELLOW_DATA,
                default=options.get(OPT_SHARE_FELLOW_DATA, SHARE_FELLOW_DATA_DEFAULT),
            ): bool,
        }
    )


class FellowStaggOptionsFlowHandler(_WifiSetupMixin, config_entries.OptionsFlow):
    """Handle connection, polling and Wi-Fi provisioning options."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        # Don't assign to self.config_entry (deprecated since HA 2024.11);
        # keep our own reference for compatibility with older versions.
        self._entry = config_entry
        self._target = None
        self._switch_task = None
        self._upload_task = None
        self._upload_version = None
        self._reset_confirmed = False
        self._reset_task = None
        self._reset_info = None
        self._reset_error = False
        self._reset_settings_task = None
        self._reset_settings_failed = None

    def _coordinator(self) -> Any:
        return (self.hass.data.get(DOMAIN) or {}).get(self._entry.entry_id)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show supported connection, polling and Wi-Fi provisioning options."""
        if self._entry.data.get(RESET_SETUP_PENDING):
            return await self.async_step_reset_reconnect()
        coordinator = self._coordinator()
        if coordinator is None:
            return await self.async_step_polling(user_input)
        menu = ["connection", "polling", "presets"]
        # Always offer the firmware tools; each step explains when it can't act
        # (e.g. over Bluetooth, with no Wi-Fi/HTTP connection) instead of hiding.
        menu.append("advanced")
        # Offer Wi-Fi setup whenever a BLE address is known, including BLE-only entries:
        # provisioning Wi-Fi then unlocks the Wi-Fi features.
        if _find_ble_address(self.hass, self._entry):
            menu.append("wifi_setup")
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_advanced(self, user_input=None):
        return self.async_show_menu(step_id="advanced", menu_options=[
            "upload_firmware", "switch_firmware", "factory_reset"
        ])

    async def async_step_presets(self, user_input=None):
        values = {**BREW_PRESETS_C, **self._entry.options.get("brew_presets", {})}
        if user_input is not None:
            return self.async_create_entry(title="", data={
                **self._entry.options, "brew_presets": dict(user_input)
            })
        selector = NumberSelector(NumberSelectorConfig(
            min=40, max=100, step=0.5, mode=NumberSelectorMode.BOX, unit_of_measurement="°C"
        ))
        return self.async_show_form(step_id="presets", data_schema=vol.Schema({
            vol.Required(key, default=values[key]): selector for key in BREW_PRESETS_C
        }))

    async def async_step_factory_reset(self, user_input=None):
        """Explicit confirmation; Wi-Fi-only remains exclusive."""
        if self._entry.data.get(RESET_SETUP_PENDING):
            return await self.async_step_reset_reconnect()
        mode = self._entry.options.get("connection_mode", self._entry.data.get("connection_mode", "wifi"))
        self._wifi_address = self._entry.options.get("ble_address") or self._entry.data.get("ble_address")
        if mode == "wifi" or not self._wifi_address:
            return self.async_abort(reason="reset_requires_ble")
        errors = {}
        if user_input is not None:
            if user_input.get("confirm") is True:
                self._reset_confirmed = True
                return await self.async_step_resetting()
            errors["base"] = "not_confirmed"
        return self.async_show_form(
            step_id="factory_reset", errors=errors,
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
        )

    async def _async_reset_kettle(self):
        # Release the normal integration first: it must not reconnect or restore
        # preferences while the kettle is being reset and provisioned again.
        if not await self.hass.config_entries.async_unload(self._entry.entry_id):
            raise RuntimeError("Could not release the kettle connection")
        client = None
        def dispatched():
            data = {**self._entry.data, RESET_SETUP_PENDING: True, "base_url": "",
                    "connection_mode": "ble", "ble_address": self._wifi_address}
            self.hass.config_entries.async_update_entry(self._entry, data=data)
        try:
            # Releasing the entry drops the coordinator's GATT link; the kettle (and any
            # proxy slot) needs a few seconds to re-advertise as connectable before we can
            # open a fresh connection — more so when it was heating and the slot was busy.
            # Retry the connect for a window instead of failing on the first empty advert.
            deadline = monotonic() + 45
            while client is None and monotonic() < deadline:
                try:
                    client = await _async_ble_connect(self.hass, self._wifi_address)
                except Exception as err:  # noqa: BLE001 - busy proxy slot / transient; retry in-window
                    _LOGGER.debug("factory reset: connect attempt failed, will retry: %s", err)
                    client = None
                if client is None:
                    await asyncio.sleep(3)
            if client is None:
                raise ConnectionError("Kettle not reachable over Bluetooth")
            await async_factory_reset(client, dispatched)
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            if not self._entry.data.get(RESET_SETUP_PENDING):
                await self.hass.config_entries.async_setup(self._entry.entry_id)

    async def async_step_resetting(self, user_input=None):
        if not self._reset_confirmed:
            return await self.async_step_factory_reset()
        if self._reset_task is None:
            self._reset_task = self.hass.async_create_task(self._async_reset_kettle())
        if not self._reset_task.done():
            return self.async_show_progress(step_id="resetting", progress_action="resetting",
                                            progress_task=self._reset_task)
        try:
            self._reset_task.result()
        except Exception:
            _LOGGER.warning("Fellow Stagg factory reset did not complete", exc_info=True)
            self._reset_error = True
        self._reset_task = None
        self._reset_confirmed = False
        if not self._entry.data.get(RESET_SETUP_PENDING):
            return self.async_show_progress_done(next_step_id="reset_unavailable")
        return self.async_show_progress_done(
            next_step_id="reset_recovery" if self._reset_error else "reset_reconnect")

    async def async_step_reset_unavailable(self, user_input=None):
        return self.async_abort(reason="reset_unavailable")

    async def async_step_reset_recovery(self, user_input=None):
        # Retrying here only reads the kettle. Never repeat the erase command.
        if user_input is not None:
            return await self.async_step_reset_reconnect()
        return self.async_show_form(step_id="reset_recovery", data_schema=vol.Schema({}))

    async def _async_reset_reconnect(self):
        self._wifi_address = self._entry.data.get("ble_address")
        async with asyncio.timeout(60):
            while True:
                info = await _async_ble_kettle_info(self.hass, self._wifi_address)
                if info and info.get("firmware") and info.get("name") and "ip" in info and "ssid" in info:
                    # An existing Wi-Fi configuration is not proof of a completed
                    # factory reset. Leave the user in recovery instead.
                    if info.get("ip") or info.get("ssid"):
                        raise RuntimeError("Kettle still reports Wi-Fi configuration")
                    await _async_ble_confirm_beep(self.hass, self._wifi_address)  # audible "reset done"
                    return info
                await asyncio.sleep(2)

    async def async_step_reset_reconnect(self, user_input=None):
        if self._reset_task is None:
            self._reset_task = self.hass.async_create_task(self._async_reset_reconnect())
        if not self._reset_task.done():
            return self.async_show_progress(step_id="reset_reconnect", progress_action="reset_reconnect",
                                            progress_task=self._reset_task)
        try:
            self._reset_info = self._reset_task.result()
        except Exception:
            self._reset_info = None
        self._reset_task = None
        return self.async_show_progress_done(
            next_step_id="reset_settings" if self._reset_info else "reset_recovery")

    def _reset_settings_defaults(self) -> dict:
        """Starter values pre-filled from Home Assistant's own configuration."""
        cfg = self.hass.config
        try:
            from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
            fahrenheit = cfg.units is US_CUSTOMARY_SYSTEM
        except Exception:  # noqa: BLE001 - fall back to metric if the check is unavailable
            fahrenheit = False
        elevation = getattr(cfg, "elevation", 0) or 0
        altitude = max(MIN_ALTITUDE_M, min(MAX_ALTITUDE_M, round(elevation / 30) * 30))
        language = HA_LANGUAGE_TO_KETTLE.get((cfg.language or "en").lower(), "english")
        if language not in LANGUAGE_OPTIONS:
            language = "english"
        return {
            "units": "Fahrenheit" if fahrenheit else "Celsius",
            "target_temp": 90,  # °C; the form always takes Celsius regardless of display units
            "altitude_m": altitude,
            "clock_mode": "digital",
            "hold_minutes": 0,
            "chime": True,
            "pre_boil": False,
            "guide": False,
            "language": language,
        }

    @staticmethod
    def _dropdown(options):
        return SelectSelector(SelectSelectorConfig(
            options=[str(o) for o in options], mode=SelectSelectorMode.DROPDOWN))

    def _reset_settings_schema(self, defaults: dict):
        return vol.Schema({
            vol.Required("units", default=defaults["units"]):
                self._dropdown(["Celsius", "Fahrenheit"]),
            vol.Required("target_temp", default=defaults["target_temp"]):
                vol.All(vol.Coerce(float), vol.Range(min=40, max=100)),
            vol.Required("altitude_m", default=defaults["altitude_m"]):
                vol.All(vol.Coerce(int), vol.Range(min=MIN_ALTITUDE_M, max=MAX_ALTITUDE_M)),
            vol.Required("clock_mode", default=defaults["clock_mode"]):
                self._dropdown(CLOCK_MODE_CHOICES),
            vol.Required("hold_minutes", default=str(defaults["hold_minutes"])):
                self._dropdown(HOLD_MINUTE_CHOICES),
            vol.Required("language", default=defaults["language"]):
                self._dropdown(LANGUAGE_OPTIONS),
            vol.Required("chime", default=defaults["chime"]): bool,
            vol.Required("pre_boil", default=defaults["pre_boil"]): bool,
            vol.Required("guide", default=defaults["guide"]): bool,
        })

    def _reset_settings_plan(self, user_input: dict) -> dict:
        """Translate the form input into the {name: value} map async_apply_settings writes."""
        altitude = round(int(user_input["altitude_m"]) / 30) * 30
        altitude = max(MIN_ALTITUDE_M, min(MAX_ALTITUDE_M, altitude))
        return {
            "units": user_input["units"],
            "target_temp": float(user_input["target_temp"]),
            "altitude_m": altitude,
            "clock_mode": CLOCK_MODE_CHOICES.index(user_input["clock_mode"]),
            "hold_minutes": int(user_input["hold_minutes"]),
            "language": LANGUAGE_INDEX[user_input["language"]],
            "chime_level": 1 if user_input["chime"] else 0,
            "boil": bool(user_input["pre_boil"]),
        }

    async def _async_apply_reset_settings(self, plan: dict, guide: bool) -> list[str]:
        """Open a fresh BLE connection and write the starter settings; return unconfirmed names.

        `plan` is written and verified over B5; `guide` is a best-effort B6 console write
        (`setsetting guide`) that can't be read back on 1.2.26, so it is reported only if the
        send itself fails.
        """
        client = await _async_ble_connect(self.hass, self._wifi_address)
        if client is None:
            return [*plan, "guide"]  # none applied; the kettle is unreachable
        try:
            failed = await async_apply_settings(client, plan)
            if not await async_apply_guide(client, guide):
                failed = [*failed, "guide"]
            await async_play_tune(client)  # celebratory "setup complete" chime; best-effort
            return failed
        finally:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def async_step_reset_settings(self, user_input=None):
        """Offer to restore a starter set of kettle settings, pre-filled from HA."""
        if not self._reset_info:
            return await self.async_step_reset_reconnect()
        if user_input is not None:
            # Submit applies exactly what is selected (no separate opt-in checkbox).
            guide = bool(user_input.get("guide", True))
            self._reset_settings_task = self.hass.async_create_task(
                self._async_apply_reset_settings(self._reset_settings_plan(user_input), guide))
            return await self.async_step_reset_settings_apply()
        defaults = self._reset_settings_defaults()
        return self.async_show_form(
            step_id="reset_settings", data_schema=self._reset_settings_schema(defaults),
            description_placeholders={"name": self._reset_info["name"]},
        )

    async def async_step_reset_settings_apply(self, user_input=None):
        if self._reset_settings_task is None:
            return await self.async_step_reset_wifi_choice()
        if not self._reset_settings_task.done():
            return self.async_show_progress(
                step_id="reset_settings_apply", progress_action="reset_settings_apply",
                progress_task=self._reset_settings_task)
        try:
            self._reset_settings_failed = self._reset_settings_task.result()
        except Exception:  # noqa: BLE001 - applying settings never blocks finishing setup
            self._reset_settings_failed = None
        self._reset_settings_task = None
        if self._reset_settings_failed:
            # Let the user know which values to re-apply from the entities; never block setup.
            persistent_notification.async_create(
                self.hass,
                "These starter settings could not be confirmed over Bluetooth and may need to be "
                "set again from the kettle's entities: " + ", ".join(self._reset_settings_failed) + ".",
                title="Fellow Stagg: finish kettle setup",
                notification_id=f"{DOMAIN}_reset_settings_{self._entry.entry_id}",
            )
        return self.async_show_progress_done(next_step_id="reset_wifi_choice")

    async def async_step_reset_wifi_choice(self, user_input=None):
        if not self._reset_info:
            return await self.async_step_reset_reconnect()
        if user_input is not None:
            if user_input.get("use_wifi", True):
                return await self.async_step_wifi_setup()
            data = {**self._entry.data, "base_url": "", "connection_mode": "ble"}
            data.pop(RESET_SETUP_PENDING, None)
            self.hass.config_entries.async_update_entry(
                self._entry, data=data,
                options={**self._entry.options, "connection_mode": "ble", "ble_address": self._wifi_address},
            )
            self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
            return self.async_abort(reason="reset_setup_done")
        return self.async_show_form(
            step_id="reset_wifi_choice",
            data_schema=vol.Schema({vol.Required("use_wifi", default=True): bool}),
            description_placeholders={"name": self._reset_info["name"],
                                      "firmware": self._reset_info["firmware"]},
        )

    async def async_step_connection(self, user_input=None):
        errors = {}
        values = {
            "connection_mode": self._entry.options.get("connection_mode", self._entry.data.get("connection_mode", "wifi")),
            "ble_address": self._entry.options.get("ble_address", self._entry.data.get("ble_address", "")),
            "base_url": self._entry.data.get("base_url", ""),
        }
        # Reuse the integration's active GATT connection; do not compete with it.
        # Reading an address is allowed in BLE-only; HTTP remains opt-in below.
        if not values["base_url"] and (user_input is None or user_input.get("connection_mode") != "ble"):
            coordinator = self._coordinator()
            ble = getattr(getattr(coordinator, "kettle", None), "ble", None)
            if ble is not None:
                try:
                    values["base_url"] = await ble.async_get_wifi_url() or ""
                except Exception:
                    pass  # Optional discovery; retain the manual field without logging raw B4.
        if user_input is not None:
            user_input = dict(user_input)
            if not user_input.get("base_url") and values["base_url"]:
                user_input["base_url"] = values["base_url"]
            values.update(user_input)
            mode = values["connection_mode"]
            address = (values.get("ble_address") or "").strip()
            url = (values.get("base_url") or "").strip()
            if mode in ("ble", "auto") and not address:
                errors["base"] = "ble_address_required"
            elif mode != "ble":
                if not url:
                    errors["base_url"] = "wifi_url_required"
                else:
                    try:
                        url = KettleHttpClient(url).root_url.rstrip("/")
                        # Auto must remain selectable during a Wi-Fi outage; BLE is its fallback.
                        if mode == "wifi" and not await _probe_kettle(async_get_clientsession(self.hass), url):
                            errors["base_url"] = "not_fellow_stagg"
                    except ValueError:
                        errors["base_url"] = "invalid_url"
            if not errors:
                if mode != "ble":
                    self.hass.config_entries.async_update_entry(
                        self._entry, data={**self._entry.data, "base_url": url}
                    )
                return self.async_create_entry(title="", data={
                    **self._entry.options, "connection_mode": mode, "ble_address": address,
                })
        return self.async_show_form(step_id="connection", errors=errors, data_schema=vol.Schema({
            vol.Required("connection_mode", default=values["connection_mode"]): vol.In(["wifi", "ble", "auto"]),
            vol.Optional("ble_address", default=values["ble_address"]): str,
            vol.Optional("base_url", default=values["base_url"]): str,
        }))

    async def async_step_wifi_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Move the kettle to another Wi-Fi network (or re-join after a password change)."""
        self._wifi_address = _find_ble_address(self.hass, self._entry)
        if not self._wifi_address:
            return self.async_abort(reason="ble_unreachable")
        return await super().async_step_wifi_setup(user_input)

    async def _async_wifi_setup_done(self, info: dict[str, Any]) -> FlowResult:
        data = {**self._entry.data, "base_url": f"http://{info['ip']}", "ble_address": self._wifi_address}
        data.pop(RESET_SETUP_PENDING, None)
        if info.get("name"):
            data["device_name"] = info["name"]
        if info.get("mac"):
            data["mac"] = format_mac(info["mac"])
        options = dict(self._entry.options)
        if options.get("connection_mode", self._entry.data.get("connection_mode", "wifi")) == "ble":
            options["connection_mode"] = "auto"  # Wi-Fi is set up now; unlock the Wi-Fi features
        self.hass.config_entries.async_update_entry(self._entry, data=data, options=options)
        self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
        return self.async_abort(
            reason="wifi_setup_done",
            description_placeholders={"ssid": info.get("ssid") or "?", "ip": info["ip"]},
        )

    async def async_step_polling(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Polling intervals."""
        if user_input is not None:
            return self.async_create_entry(title="", data={**self._entry.options, **user_input})
        return self.async_show_form(
            step_id="polling",
            data_schema=_options_schema(self._entry),
        )


    def _firmware_http_blocked_abort(self, coordinator: Any, ble_only_reason: str) -> FlowResult:
        """Abort a firmware step that needs HTTP, with the fitting reason.

        If a Wi-Fi URL is configured but the kettle can't be reached over HTTP there, say so
        (the user has already set Auto/Wi-Fi). Otherwise it's BLE-only / no URL: point to Auto.
        """
        url = self._entry.data.get("base_url") or ""
        mode = self._entry.options.get(
            "connection_mode", self._entry.data.get("connection_mode", "wifi")
        )
        if url and mode != "ble":
            return self.async_abort(
                reason="firmware_http_unreachable",
                description_placeholders={"url": url},
            )
        return self.async_abort(
            reason=ble_only_reason,
            description_placeholders={
                "transport": coordinator.connection_label or "the current connection",
            },
        )

    async def async_step_switch_firmware(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm booting the firmware in the kettle's other partition (setpart + reset)."""
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        firmware = coordinator.firmware or {}
        running_version = firmware.get("current_version")
        if not running_version:
            # The partition page is read over the kettle's Wi-Fi HTTP connection; without it
            # (Bluetooth, or a URL that can't be reached) the firmware is unknown here.
            return self._firmware_http_blocked_abort(coordinator, "firmware_not_read")
        target = coordinator.firmware_switch_target()
        if target is None:
            # The other OTA partition is empty or holds an unbootable image.
            return self.async_abort(
                reason="no_other_firmware",
                description_placeholders={"running_version": running_version},
            )
        if target[1] == running_version:
            # Both partitions hold the same firmware: nothing to up/downgrade to.
            return self.async_abort(
                reason="firmware_same_version",
                description_placeholders={"running_version": running_version},
            )
        if not coordinator.kettle.supports_legacy:
            # Booting the other partition (setpart + reset) runs only over the legacy Wi-Fi CLI.
            return self.async_abort(
                reason="legacy_firmware_required",
                description_placeholders={
                    "running_version": running_version,
                    "transport": coordinator.connection_label or "the current connection",
                },
            )
        errors: dict[str, str] = {}
        if user_input is not None:
            data = coordinator.data or {}
            if not user_input.get("confirm"):
                errors["base"] = "not_confirmed"
            elif data.get("power") is not False:
                errors["base"] = "kettle_heating"
            else:
                self._target = target
                return await self.async_step_switching()
        return self.async_show_form(
            step_id="switch_firmware",
            data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
            description_placeholders={
                "running_version": firmware.get("current_version") or "?",
                "running_partition": firmware.get("running") or "?",
                "target_version": target[1],
                "target_partition": target[0],
            },
            errors=errors,
        )

    async def async_step_switching(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Switch and wait for the kettle to come back on the target firmware."""
        partition, version = self._target
        if self._switch_task is None:
            self._switch_task = self.hass.async_create_task(
                self._coordinator().async_switch_partition_and_wait(partition, version)
            )
        if not self._switch_task.done():
            return self.async_show_progress(
                step_id="switching",
                progress_action="switching",
                progress_task=self._switch_task,
                description_placeholders={"target_version": version},
            )
        try:
            switched = self._switch_task.result()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Switching the Fellow Stagg firmware failed")
            switched = False
        return self.async_show_progress_done(
            next_step_id="switch_done" if switched else "switch_failed"
        )

    async def async_step_switch_done(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_abort(
            reason="firmware_switched", description_placeholders={"target_version": self._target[1]}
        )

    async def async_step_switch_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_abort(
            reason="firmware_switch_failed", description_placeholders={"target_version": self._target[1]}
        )

    async def async_step_upload_firmware(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Pick a firmware .img from the browser and flash it onto the kettle."""
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        if not coordinator.kettle.supports_firmware_upload:
            return self._firmware_http_blocked_abort(coordinator, "firmware_upload_unavailable")
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = await self._read_uploaded_firmware(user_input["firmware_file"])
                info = parse_esp_app_image(data)
            except FirmwareImageError as err:
                _LOGGER.warning("Rejected firmware upload: %s", err)
                errors["base"] = "invalid_firmware"
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Could not read uploaded firmware: %s", err)
                errors["base"] = "read_failed"
            else:
                kettle_data = coordinator.data or {}
                if kettle_data.get("power") is not False:
                    errors["base"] = "kettle_heating"
                else:
                    self._firmware_blob = data
                    self._upload_version = info["version"]
                    return await self.async_step_uploading()
        return self.async_show_form(
            step_id="upload_firmware",
            data_schema=vol.Schema(
                {vol.Required("firmware_file"): FileSelector(FileSelectorConfig(accept=".img,.bin"))}
            ),
            errors=errors,
        )

    async def _read_uploaded_firmware(self, file_id: str) -> bytes:
        """Read the uploaded file's bytes off disk (blocking, so run in the executor)."""
        def _read() -> bytes:
            with process_uploaded_file(self.hass, file_id) as path:
                with path.open("rb") as handle:
                    return handle.read(MAX_FIRMWARE_SIZE + 1)

        return await self.hass.async_add_executor_job(_read)

    async def async_step_uploading(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Flash the uploaded firmware and wait for the kettle to come back."""
        if self._upload_task is None:
            self._upload_task = self.hass.async_create_task(
                self._coordinator().async_install_firmware_and_wait(self._firmware_blob)
            )
        if not self._upload_task.done():
            return self.async_show_progress(
                step_id="uploading",
                progress_action="uploading",
                progress_task=self._upload_task,
                description_placeholders={"version": self._upload_version or "?"},
            )
        try:
            installed = self._upload_task.result()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Uploading the Fellow Stagg firmware failed")
            installed = False
        return self.async_show_progress_done(
            next_step_id="upload_done" if installed else "upload_failed"
        )

    async def async_step_upload_done(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_abort(
            reason="firmware_uploaded", description_placeholders={"version": self._upload_version or "?"}
        )

    async def async_step_upload_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_abort(
            reason="firmware_upload_failed", description_placeholders={"version": self._upload_version or "?"}
        )


class FellowStaggConfigFlow(_WifiSetupMixin, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for the Fellow Stagg integration."""

    VERSION = 2

    @callback
    def _async_remember_ble_address(
        self, entry: config_entries.ConfigEntry, address: str, mac: str | None = None
    ) -> None:
        """Store a BLE address (and Wi-Fi MAC) of an existing kettle so later adverts match it (#23).

        Only data is updated, which does not reload the entry.
        """
        data = dict(entry.data or {})
        known = [a for a in data.get("ble_known_addresses") or () if a]
        changed = False
        if address and _normalize_ble_address(address) not in {_normalize_ble_address(a) for a in known}:
            known = (known + [address])[-8:]
            data["ble_known_addresses"] = known
            changed = True
        if mac and not data.get("mac"):
            data["mac"] = mac
            changed = True
        if changed:
            self.hass.config_entries.async_update_entry(entry, data=data)

    def _async_existing_kettle_entry(
        self, base_url: str | None, mac: str | None = None
    ) -> config_entries.ConfigEntry | None:
        """Existing (non-ignored) entry that already controls this kettle, matched by host or MAC (#23)."""
        for entry in self._async_current_entries(include_ignore=False):
            if _entry_matches_kettle(entry, base_url, mac):
                return entry
        return None

    def _ble_entry_data(self) -> dict[str, Any]:
        """BLE address/name and the kettle's device name/MAC learned during this flow."""
        keys = ("ble_address", "ble_name", "device_name", "mac")
        return {k: self.context[k] for k in keys if self.context.get(k)}

    async def _async_ble_suggested_url(self, address: str) -> str | None:
        """Read the kettle's info over BLE; remember name/MAC and return http://IP if on Wi-Fi."""
        info = await _async_ble_kettle_info(self.hass, address)
        if not info:
            return None
        if info.get("name"):
            self.context["device_name"] = info["name"]
        if info.get("mac"):
            self.context["mac"] = format_mac(info["mac"])
        return f"http://{info['ip']}" if info.get("ip") else None

    async def _async_suggested_url_for(self, address: str) -> str | None:
        """Best-effort kettle URL for a BLE address: its advertisement first, then a BLE read."""
        for info in async_discovered_service_info(self.hass):
            if info.address == address:
                for _mid, data in (getattr(info, "manufacturer_data", None) or {}).items():
                    if isinstance(data, (bytes, bytearray)):
                        ip = _extract_ip_from_data(bytes(data))
                        if ip:
                            return f"http://{ip}"
                break
        return await self._async_ble_suggested_url(address)

    async def async_step_wifi_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        self._wifi_address = self.context.get("ble_address")
        if not self._wifi_address:
            return self.async_abort(reason="ble_unreachable")
        return await super().async_step_wifi_setup(user_input)

    async def _async_wifi_setup_done(self, info: dict[str, Any]) -> FlowResult:
        """Kettle is on Wi-Fi: add it with its new address."""
        base_url = f"http://{info['ip']}"
        if info.get("name"):
            self.context["device_name"] = info["name"]
        if info.get("mac"):
            self.context["mac"] = format_mac(info["mac"])
        session = async_get_clientsession(self.hass)
        for _ in range(10):  # the web server needs a moment after joining the network
            if await _probe_kettle(session, base_url):
                break
            await asyncio.sleep(2)
        if self.unique_id is None or str(self.unique_id).startswith("ble:"):
            await self.async_set_unique_id(base_url, raise_on_progress=False)
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.source == SOURCE_IGNORE:
                continue
            if self.context.get("mac") and entry.data.get("mac") == self.context["mac"]:
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "base_url": base_url, **self._ble_entry_data()}
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="already_configured")
        data = {"base_url": base_url, "connection_mode": "auto", **self._ble_entry_data()}
        return self.async_create_entry(title=f"Fellow Stagg ({base_url})", data=data)

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> FellowStaggOptionsFlowHandler:
        """Return the options flow handler."""
        return FellowStaggOptionsFlowHandler(config_entry)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Let the user change the kettle's base URL (e.g. after a DHCP IP change)."""
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None:
            return self.async_abort(reason="unknown")
        errors: dict[str, str] = {}
        if user_input is not None:
            base_url = (user_input.get("base_url") or "").strip()
            if not base_url:
                errors["base_url"] = "required"
            else:
                if not base_url.startswith(("http://", "https://")):
                    base_url = f"http://{base_url}"
                session = async_get_clientsession(self.hass)
                if not await _probe_kettle(session, base_url):
                    errors["base_url"] = "not_fellow_stagg"
                else:
                    self.hass.config_entries.async_update_entry(
                        entry, data={**entry.data, "base_url": base_url}
                    )
                    await self.hass.config_entries.async_reload(entry.entry_id)
                    return self.async_abort(reason="reconfigure_successful")
        current = (entry.data or {}).get("base_url", "")
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({vol.Required("base_url", default=current): str}),
            errors=errors,
        )

    async def async_step_dhcp(self, discovery_info: Any) -> FlowResult:
        """The kettle (hostname EKG-xx-xx-xx) got a DHCP lease: follow IP changes, or offer it."""
        ip = str(discovery_info.ip)
        hostname = (discovery_info.hostname or "").lower()
        mac = format_mac(discovery_info.macaddress)
        base_url = f"http://{ip}"
        session = async_get_clientsession(self.hass)
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.source == SOURCE_IGNORE:
                continue
            same_kettle = (
                entry.data.get("mac") == mac
                or (entry.data.get("device_name") or "").lower() == hostname
                or _norm_url(entry.data.get("base_url")) == _norm_url(base_url)
            )
            if not same_kettle:
                continue
            updates: dict[str, Any] = {}
            if entry.data.get("mac") != mac:
                updates["mac"] = mac
            if _norm_url(entry.data.get("base_url")) != _norm_url(base_url) and await _probe_kettle(
                session, base_url
            ):
                updates["base_url"] = base_url
            if updates:
                self.hass.config_entries.async_update_entry(entry, data={**entry.data, **updates})
                if "base_url" in updates:
                    _LOGGER.info("Fellow Stagg moved to %s; updating the integration", base_url)
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_abort(reason="already_configured")

        if not await _probe_kettle(session, base_url):
            return self.async_abort(reason="not_fellow_stagg")
        await self.async_set_unique_id(base_url)
        self._abort_if_unique_id_configured()
        self.context["mac"] = mac
        self.context["device_name"] = discovery_info.hostname
        self.context["title_placeholders"] = {"base_url": base_url}
        self.context["dhcp_base_url"] = base_url
        return await self.async_step_dhcp_confirm()

    async def async_step_dhcp_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        base_url = self.context["dhcp_base_url"]
        if user_input is not None:
            return await self._async_add_network_kettle(base_url)
        self._set_confirm_only()
        return self.async_show_form(
            step_id="dhcp_confirm", description_placeholders={"base_url": base_url}
        )

    async def async_step_zeroconf(
        self, discovery_info: Any = None
    ) -> FlowResult:
        """Handle mDNS discovery: probe _http._tcp services for our kettle CLI."""
        # Form submit from same step (user clicked Add; Ignore is handled by discovery card)
        is_form_submit = (
            discovery_info is None
            or (isinstance(discovery_info, dict) and "host" not in discovery_info)
        )
        if is_form_submit and self.unique_id:
            # We already showed the form; unique_id was set to base_url
            base_url = self.context.get("zeroconf_base_url") or self.unique_id
            if base_url:
                return await self._async_add_network_kettle(base_url)

        def _get(key: str, default: Any = ""):
            if discovery_info is None:
                return default
            if hasattr(discovery_info, key):
                return getattr(discovery_info, key) or default
            if isinstance(discovery_info, dict):
                return discovery_info.get(key, default)
            return default

        # ZeroconfServiceInfo has .host (str of ip_address), .hostname, .ip_address, .addresses
        host = (str(_get("host", "") or _get("address", "") or _get("hostname", "") or "")).strip()
        if not host:
            ip_attr = _get("ip_address", None)
            if ip_attr is not None:
                host = str(ip_attr).strip()
        if not host:
            addrs = _get("addresses", None)
            if isinstance(addrs, (list, tuple)) and addrs:
                host = str(addrs[0]).strip()
        port = _get("port") or 80
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = 80

        if not host:
            return self.async_abort(reason="invalid_host")

        base_url = _build_base_url(host, port)
        if not base_url:
            return self.async_abort(reason="invalid_host")

        # Probe: GET /cli?cmd=state and check for our CLI fingerprint (mode=, tempr=)
        session = async_get_clientsession(self.hass)
        if not await _probe_kettle(session, base_url):
            return self.async_abort(reason="not_fellow_stagg")

        # If any existing entry already has this base_url (e.g. added via BLE with ble: unique_id), don't rediscover
        base_norm = _norm_url(base_url)
        discovered_ip: str | None = await _resolve_host_to_ip(self.hass, host)
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.source == SOURCE_IGNORE:
                continue
            if _norm_url(entry.data.get("base_url")) == base_norm:
                return self.async_abort(reason="already_configured")
            # Same kettle can appear as hostname (e.g. stagg-xxx.local) vs IP in config; match by resolved IP
            if discovered_ip:
                entry_base = entry.data.get("base_url")
                entry_host = urlparse(entry_base).hostname if entry_base else None
                if entry_host:
                    entry_ip = await _resolve_host_to_ip(self.hass, entry_host)
                    if entry_ip and entry_ip == discovered_ip:
                        return self.async_abort(reason="already_configured")

        # Use base_url as unique_id so rediscovery with same IP updates the entry
        await self.async_set_unique_id(base_url)
        self._abort_if_unique_id_configured(updates={"base_url": base_url})

        self.context["title_placeholders"] = {"base_url": base_url}
        self.context["zeroconf_base_url"] = base_url
        # confirm_only + empty schema: discovery card shows Add and Ignore as two buttons
        self._set_confirm_only()
        persistent_notification.async_create(
            self.hass,
            f"A Fellow Stagg kettle was discovered at **{base_url}**.\n\n"
            "[**Add or ignore in Discovered**](/config/integrations)",
            title="Fellow Stagg kettle discovered",
            notification_id=f"fellow_stagg_discovery_{base_url}",
        )
        return self.async_show_form(
            step_id="zeroconf",
            data_schema=vol.Schema({}),
            description_placeholders={"base_url": base_url},
        )

    async def async_step_bluetooth(self, discovery_info=None):
        if discovery_info is not None:
            address = discovery_info.get("address") if isinstance(discovery_info, dict) else discovery_info.address
            name = discovery_info.get("name") if isinstance(discovery_info, dict) else discovery_info.name
            is_kettle = _is_kettle_advert(discovery_info)
            if not address or is_kettle is False:
                return self.async_abort(reason="invalid_discovery_info")
            self.context["ble_address"] = address
            if name:
                self.context["ble_name"] = name
            adv_ip = _adv_ip(discovery_info)
            for entry in self._async_current_entries():
                if _entry_matches_ble(entry, address, name, adv_ip):
                    if entry.source != SOURCE_IGNORE:
                        self._async_remember_ble_address(entry, address)
                    return self.async_abort(reason="already_configured")
            # An existing entry can hold no or another BLE address for this kettle (#23). Read its
            # Wi-Fi MAC/IP once and, if it is a kettle we already have, remember the address so the
            # next advert matches without a connect. A nameless advert with only the generic UUID
            # must also prove to be a kettle here (#27).
            if is_kettle is None or self._async_current_entries(include_ignore=False):
                info = await _async_ble_kettle_info(self.hass, address)
                if is_kettle is None and not (info and (info.get("firmware") or info.get("name"))):
                    return self.async_abort(reason="invalid_discovery_info")
                if info:
                    mac = format_mac(info["mac"]) if info.get("mac") else None
                    url = f"http://{info['ip']}" if info.get("ip") else None
                    for entry in self._async_current_entries(include_ignore=False):
                        if _entry_matches_kettle(entry, url, mac):
                            self._async_remember_ble_address(entry, address, mac)
                            return self.async_abort(reason="already_configured")
            # A Wi-Fi-only entry stores no BLE address, so the kettle it controls can't be matched
            # above and would be rediscovered on every advert (#11). Treat it as configured; another
            # kettle can still be added from "Add integration", or Bluetooth enabled from Configure.
            for entry in self._async_current_entries(include_ignore=False):
                if not (entry.options.get("ble_address") or entry.data.get("ble_address")):
                    return self.async_abort(reason="already_configured")
            # The kettle can advertise from changing addresses (or via several proxies); keep one
            # discovery card instead of a new flow, and BLE connect attempt, per address.
            await self.async_set_unique_id("ble:" + _normalize_ble_address(address))
            self._abort_if_unique_id_configured()
            if any(
                flow["flow_id"] != self.flow_id and flow["context"].get("source") == config_entries.SOURCE_BLUETOOTH
                for flow in self._async_in_progress(include_uninitialized=True)
            ):
                return self.async_abort(reason="already_in_progress")
        return await self.async_step_user()

    async def async_step_bluetooth_menu(self, user_input=None):
        """Provide the registered menu step required by HA's flow manager."""
        return self.async_show_menu(
            step_id="bluetooth_menu",
            menu_options=["wifi_setup", "bluetooth_only", "bluetooth_configure"],
            description_placeholders={
                "name": self.context.get("device_name") or self.context.get("ble_name") or "Fellow Stagg",
            },
        )

    async def async_step_bluetooth_only(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add the kettle as Bluetooth-only, skipping Wi-Fi setup.

        Wi-Fi-only features (firmware tools, current screen) are hidden;
        the user can enable Wi-Fi later from Configure to unlock them.
        """
        address = self.context.get("ble_address")
        if not address:
            return self.async_abort(reason="active_proxy_required")
        await self.async_set_unique_id("ble:" + _normalize_ble_address(address))
        self._abort_if_unique_id_configured()
        data = {"connection_mode": "ble", **self._ble_entry_data()}
        return self.async_create_entry(title="Fellow Stagg", data=data)

    async def async_step_bluetooth_configure(
        self, user_input: dict[str, Any] | str | None = None
    ) -> FlowResult:
        """Form to enter or confirm base URL after BLE discovery."""
        errors: dict[str, str] = {}
        suggested_url: str | None = None
        if isinstance(user_input, str):
            suggested_url = user_input or None
            if suggested_url:
                self.context["ble_suggested_url"] = suggested_url
            user_input = None
        elif isinstance(user_input, dict):
            if user_input.get("action") == "ignore":
                return self.async_abort(reason="ignored")
            base_url = (user_input.get("base_url") or "").strip()
            if not base_url:
                errors["base_url"] = "required"
            else:
                session = async_get_clientsession(self.hass)
                if not await _probe_kettle(session, base_url):
                    errors["base_url"] = "not_fellow_stagg"
                else:
                    await self.async_set_unique_id(base_url)
                    self._abort_if_unique_id_configured()
                    if self._async_existing_kettle_entry(base_url, self.context.get("mac")):
                        return self.async_abort(reason="already_configured")
                    data = {"base_url": base_url}
                    data.update(self._ble_entry_data())
                    if data.get("ble_address"):
                        data["connection_mode"] = "auto"
                    return self.async_create_entry(
                        title=f"Fellow Stagg ({base_url})",
                        data=data,
                    )
            suggested_url = self.context.get("ble_suggested_url")
        else:
            suggested_url = self.context.get("ble_suggested_url")

        name = self.context.get("ble_name", "Stagg kettle")
        default_url = suggested_url or ""
        if isinstance(user_input, dict) and user_input:
            default_url = (user_input.get("base_url") or "").strip() or default_url
        if suggested_url:
            self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_configure",
            data_schema=_bluetooth_schema(suggested_url or "", default_url),
            errors=errors,
            description_placeholders={
                "name": name,
                "hint": "Find the IP in your router or on the kettle's WiFi settings, then enter http://IP",
            },
        )

    def _setup_bluetooth_devices(self):
        """Use HA's shared local/proxy discovery; do not start a private scanner."""
        configured = {
            _normalize_ble_address(entry.options.get("ble_address") or entry.data.get("ble_address"))
            for entry in self._async_current_entries()
        }
        return {
            info.address: (info.name or info.address)
            for info in async_discovered_service_info(self.hass)
            if _is_kettle_advert(info) is not False
            and _normalize_ble_address(info.address) not in configured
        }

    async def async_step_user(self, user_input=None):
        """Find a kettle before asking about optional Wi-Fi."""
        if self.context.get("ble_address") and user_input is None:
            return await self.async_step_connection_check()
        devices = self._setup_bluetooth_devices()
        choices = {f"{name} ({address})": address for address, name in devices.items()}
        errors = {}
        if user_input is not None:
            choice = user_input.get("device_or_manual")
            if choice == "rescan":
                return await self.async_step_bluetooth_search()
            if choice == "manual":
                return await self.async_step_user_manual()
            if choice == "scan":
                return await self.async_step_scan_network()
            if choice in choices:
                address = choices[choice]
                self.context.update(ble_address=address, ble_name=devices[address])
                return await self.async_step_connection_check()
            errors["base"] = "ble_unreachable"
        options = list(choices)
        options.extend(["rescan", "scan", "manual"])
        return self.async_show_form(
            step_id="user", errors=errors,
            data_schema=vol.Schema({vol.Required("device_or_manual"): SelectSelector(
                SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN, translation_key="kettle_picker"))}),
        )

    async def async_step_bluetooth_search(self, user_input=None):
        """Request a bounded fresh scan, with a visible progress screen."""
        task = getattr(self, "_bluetooth_search_task", None)
        if task is None:
            async def scan():
                request = getattr(bluetooth, "async_request_active_scan", None)
                try:
                    if request is not None:
                        await asyncio.wait_for(request(self.hass, duration=8), timeout=15)
                    else:
                        # Older HA versions already scan continuously; wait for fresh adverts.
                        await asyncio.sleep(8)
                except (TimeoutError, RuntimeError):
                    _LOGGER.debug("Bluetooth search did not complete", exc_info=True)
            task = self._bluetooth_search_task = self.hass.async_create_task(scan())
        if not task.done():
            return self.async_show_progress(step_id="bluetooth_search", progress_action="bluetooth_search", progress_task=task)
        self._bluetooth_search_task = None
        return self.async_show_progress_done(next_step_id="user")

    async def async_step_connection_check(self, user_input=None):
        """Verify a real BLE read, rather than treating an advertisement as a connection."""
        if user_input and user_input.get("action") == "manual":
            return await self.async_step_user_manual()
        address = self.context.get("ble_address")
        info = await _async_ble_kettle_info(self.hass, address) if address else None
        if not info or not (info.get("firmware") or info.get("name")):
            return self.async_show_form(
                step_id="connection_check", data_schema=vol.Schema({
                    vol.Required("action", default="retry"): SelectSelector(SelectSelectorConfig(
                        options=["retry", "manual"], translation_key="connection_check_action"))}),
                errors={"base": "ble_unreachable"},
            )
        for key, source in (("device_name", "name"), ("firmware", "firmware")):
            if info.get(source):
                self.context[key] = info[source]
        if info.get("mac"):
            self.context["mac"] = format_mac(info["mac"])
            for entry in self._async_current_entries():
                if entry.data.get("mac") == self.context["mac"]:
                    return self.async_abort(reason="already_configured")
        self.context["ble_suggested_url"] = f"http://{info['ip']}" if info.get("ip") else None
        self.context["setup_ble_verified"] = True
        return await self.async_step_wifi_choice()

    async def async_step_wifi_choice(self, user_input=None):
        """Bluetooth works; let the user opt in to Wi-Fi before any HTTP probe."""
        if not self.context.get("setup_ble_verified"):
            return await self.async_step_connection_check()
        if user_input is not None:
            if not user_input.get("use_wifi", True):
                return await self.async_step_bluetooth_only()
            self.context["connection_mode"] = "auto"
            url = self.context.get("ble_suggested_url")
            if url and await _probe_kettle(async_get_clientsession(self.hass), url):
                return await self.async_step_transport_device({
                    "ble_address": self.context["ble_address"], "base_url": url,
                })
            return self.async_show_menu(
                step_id="bluetooth_menu",
                menu_options=["wifi_setup", "bluetooth_only", "bluetooth_configure"],
                description_placeholders={"name": self.context.get("device_name") or "Fellow Stagg"},
            )
        return self.async_show_form(
            step_id="wifi_choice",
            data_schema=vol.Schema({vol.Required("use_wifi", default=True): bool}),
            description_placeholders={
                "name": self.context.get("device_name") or self.context.get("ble_name") or "Fellow Stagg",
                "firmware": self.context.get("firmware") or "?",
                "wifi_address": self.context.get("ble_suggested_url") or "—",
            },
        )

    async def async_step_transport_device(self, user_input=None):
        mode = self.context.get("connection_mode", "auto")
        errors = {}
        if user_input is not None:
            address = user_input["ble_address"].strip()
            url = (user_input.get("base_url") or "").strip()
            device = bluetooth.async_ble_device_from_address(self.hass, address, connectable=True)
            if device is None:
                errors["base"] = "active_proxy_required"
            elif mode == "auto" and not await _probe_kettle(async_get_clientsession(self.hass), url):
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id("ble:" + _normalize_ble_address(address))
                self._abort_if_unique_id_configured()
                for entry in self._async_current_entries():
                    same_address = _normalize_ble_address(entry.options.get("ble_address") or entry.data.get("ble_address")) == _normalize_ble_address(address)
                    same_url = bool(url) and _norm_url(entry.data.get("base_url")) == _norm_url(url)
                    if same_address or same_url:
                        return self.async_abort(reason="already_configured")
                data = {"connection_mode": mode, **self._ble_entry_data(), "ble_address": address}
                if mode != "ble":
                    data["base_url"] = url
                return self.async_create_entry(title="Fellow Stagg", data=data)
        schema = {vol.Required("ble_address", default=self.context.get("ble_address", "")): str}
        if mode == "auto":
            # Pre-fill the kettle URL from the BLE advertisement, or by reading its IP over BLE.
            suggested = self.context.get("ble_suggested_url")
            if not suggested and self.context.get("ble_address"):
                suggested = await self._async_suggested_url_for(self.context["ble_address"])
                self.context["ble_suggested_url"] = suggested or None
            schema[vol.Required("base_url", default=suggested or "")] = str
        return self.async_show_form(step_id="transport_device", data_schema=vol.Schema(schema), errors=errors)

    async def async_step_discovery_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step: pick a discovered BLE device or enter URL manually."""
        # Build list of discovered Stagg/EKG/Fellow BLE devices (name always starts with EKG for this kettle)
        discovered: dict[str, str] = {}
        for info in async_discovered_service_info(self.hass):
            dev_name = (getattr(info, "name", None) or getattr(info, "local_name", None) or "").strip() or ""
            name_ok = _is_stagg_ble_device(dev_name)
            service_ok = _has_stagg_service(info) and (not dev_name or name_ok)
            if name_ok or service_ok:
                discovered[info.address] = dev_name or info.address or "Stagg kettle"

        if user_input is not None:
            choice = (user_input.get("device_or_manual") or "").strip()
            if choice == "__manual__":
                return await self.async_step_user_manual()
            if choice == "__scan__":
                return await self.async_step_scan_network()
            if choice in discovered:
                # User picked a BLE device: set context and try to get URL, then show bluetooth_configure
                self.context["ble_name"] = discovered[choice]
                self.context["ble_address"] = choice
                suggested_url: str | None = None
                for info in async_discovered_service_info(self.hass):
                    if info.address == choice:
                        for _mid, data in (getattr(info, "manufacturer_data", None) or {}).items():
                            if isinstance(data, (bytes, bytearray)):
                                ip = _extract_ip_from_data(bytes(data))
                                if ip:
                                    suggested_url = f"http://{ip}"
                                    break
                        break
                if not suggested_url:
                    suggested_url = await self._async_ble_suggested_url(choice)
                self.context["ble_suggested_url"] = suggested_url or None
                if not suggested_url:
                    # Not on Wi-Fi (or unknown IP): offer setting up Wi-Fi over Bluetooth
                    return self.async_show_menu(
                        step_id="bluetooth_menu",
                        menu_options=["wifi_setup", "bluetooth_only", "bluetooth_configure"],
                        description_placeholders={"name": discovered[choice]},
                    )
                return await self.async_step_bluetooth_configure(suggested_url)

        # Show form: dropdown of devices + "Scan network" + "Enter URL manually", or scan + manual if no BLE
        if discovered:
            options: list[SelectOptionDict] = [
                SelectOptionDict(value=addr, label=f"{name} ({addr})")
                for addr, name in discovered.items()
            ]
            options.append(SelectOptionDict(value="__scan__", label="Scan network for kettles"))
            options.append(SelectOptionDict(value="__manual__", label="Enter URL manually"))
            schema = vol.Schema({
                vol.Required("device_or_manual"): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            })
            return self.async_show_form(
                step_id="user",
                data_schema=schema,
                description_placeholders={
                    "message": (
                        "If your kettle doesn't appear in the list, it may be out of Bluetooth range of this Home Assistant. "
                        "Use **Scan network for kettles** or **Enter URL manually** to add it by IP."
                    )
                },
            )

        # No BLE devices: scan local subnet so kettles show up in Discovered, then show manual URL form
        session = async_get_clientsession(self.hass)
        found_urls = await _scan_local_subnet_for_kettles(self.hass, session)
        for base_url in found_urls:
            try:
                parsed = urlparse(base_url)
                host = (parsed.hostname or base_url.replace("http://", "").split("/")[0].split(":")[0] or "").strip()
                if host:
                    await self.hass.config_entries.flow.async_init(
                        DOMAIN,
                        context={"source": SOURCE_ZEROCONF},
                        data={"host": host, "port": parsed.port or 80},
                    )
            except Exception:
                pass
        self.context["discovery_scan_found"] = found_urls
        # Show manual form so user can add by URL; if we found kettles they should appear in Discovered
        return await self.async_step_user_manual()

    async def _scan_network_progress_task(self):
        """Run network scan and return the form showing results (or manual entry)."""
        session = async_get_clientsession(self.hass)
        found = await _scan_network_for_kettles(self.hass, session)
        self.context["scan_found"] = found
        return await self._async_step_scan_network_show_result()

    async def _async_step_scan_network_show_result(self) -> FlowResult:
        """Show form with scan results or manual entry option."""
        found: list[str] = self.context.get("scan_found") or []
        options: list[SelectOptionDict] = [
            SelectOptionDict(value=url, label=url) for url in found
        ]
        options.append(SelectOptionDict(value="__manual__", label="Not found – enter URL manually"))
        if not options:
            return await self.async_step_user_manual()
        schema = vol.Schema({
            vol.Required("scan_result"): SelectSelector(
                SelectSelectorConfig(
                    options=options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        })
        return self.async_show_form(
            step_id="scan_network_result",
            data_schema=schema,
            description_placeholders={"count": str(len(found))} if found else None,
        )

    async def async_step_scan_network(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Scan local network for Fellow Stagg kettles (when mDNS discovery did not find it)."""
        if user_input is None:
            return self.async_show_progress(
                step_id="scan_network",
                progress_task=self._scan_network_progress_task(),
            )
        # Progress finished; result form was shown. Check if we have result from the progress task.
        if "scan_found" in self.context:
            return await self._async_step_scan_network_show_result()
        return await self.async_step_user_manual()

    async def async_step_scan_network_result(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle user selection from scan results."""
        if user_input is None:
            return await self.async_step_user_manual()
        choice = (user_input.get("scan_result") or "").strip()
        if choice == "__manual__":
            return await self.async_step_user_manual()
        session = async_get_clientsession(self.hass)
        if not await _probe_kettle(session, choice):
            return await self._async_step_scan_network_show_result()
        await self.async_set_unique_id(choice)
        self._abort_if_unique_id_configured()
        if self._async_existing_kettle_entry(choice, self.context.get("mac")):
            return self.async_abort(reason="already_configured")
        return await self._async_add_network_kettle(choice)

    async def _async_add_network_kettle(self, base_url):
        """Check whether the verified network kettle is also reachable over BLE."""
        try:
            devices = self._setup_bluetooth_devices()
        except RuntimeError:
            devices = {}  # No Bluetooth manager available; the verified Wi-Fi path still works.
        for address, name in devices.items():
            info = await _async_ble_kettle_info(self.hass, address)
            if not info:
                continue
            same_ip = bool(info.get("ip")) and _norm_url(base_url) == _norm_url(f"http://{info['ip']}")
            same_mac = bool(info.get("mac") and self.context.get("mac")) and format_mac(info["mac"]) == self.context["mac"]
            if same_ip or same_mac:
                self.context["ble_address"] = address
                self.context["ble_name"] = name
                return await self.async_step_connection_check()
        return self.async_create_entry(
            title=f"Fellow Stagg ({base_url})",
            data={"base_url": base_url, **self._ble_entry_data()},
        )

    async def async_step_user_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle manual entry of the kettle HTTP base URL."""
        errors: dict[str, str] = {}
        if user_input is not None:
            base_url = (user_input.get("base_url") or "").strip()
            if not base_url:
                errors["base_url"] = "required"
            else:
                session = async_get_clientsession(self.hass)
                if not await _probe_kettle(session, base_url):
                    errors["base_url"] = "not_fellow_stagg"
                else:
                    await self.async_set_unique_id(base_url)
                    self._abort_if_unique_id_configured()
                    if self._async_existing_kettle_entry(base_url, self.context.get("mac")):
                        return self.async_abort(reason="already_configured")
                    return await self._async_add_network_kettle(base_url)
        found = self.context.get("discovery_scan_found") or []
        description = (
            "**Why isn’t the kettle in Discovered?** Home Assistant only sees the kettle when its **Bluetooth adapter** "
            "receives the kettle’s BLE advertisements. If this host has no Bluetooth, or the kettle is out of range, "
            "it won’t appear there. You can always add it here: enter the kettle’s URL (e.g. **http://192.168.1.50**) "
            "or find the IP in your router or the kettle’s Wi‑Fi settings."
        )
        if found:
            description = (
                "A kettle was found on your network and may appear in **Discovered**. "
                "You can also enter its URL below to add it now.\n\n"
                "If you don’t see it in Discovered, this host may not have Bluetooth or the kettle may be out of range."
            )
        return self.async_show_form(
            step_id="user_manual",
            data_schema=vol.Schema({vol.Required("base_url"): str}),
            errors=errors,
            description_placeholders={"message": description} if description else None,
        )
