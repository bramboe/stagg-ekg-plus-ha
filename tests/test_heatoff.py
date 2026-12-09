"""S_HEATOFF (hold expired) handling for the Wi-Fi CLI path (issue #21)."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")

_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "fellow_stagg" / "kettle_http.py"
_spec = importlib.util.spec_from_file_location("fellow_stagg_kettle_http", _PATH)
kh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kh)
K = kh.KettleHttpClient if hasattr(kh, "KettleHttpClient") else next(
    v for v in vars(kh).values() if isinstance(v, type) and hasattr(v, "async_set_power"))


@pytest.mark.parametrize("mode,power,hold", [
    ("S_OFF", False, False), ("S_HEATOFF", False, False), ("S_HEAT", True, False),
    ("S_HOLD", True, True), ("S_STANDBY", True, False), (None, None, None),
])
def test_parse_power_and_hold(mode, power, hold):
    assert K._parse_power(mode) is power
    assert K._parse_hold(mode) is hold


def test_power_on_from_heatoff_goes_through_off():
    sent, states = [], iter(["S_HEATOFF", "S_OFF", "S_HEAT"])
    client = K.__new__(K)
    client._write_lock = asyncio.Lock()

    async def cli(_session, cmd):
        if cmd == "state":
            return f"mode={next(states)}"
        sent.append(cmd)
        return ""

    client._cli_command = cli
    asyncio.run(client.async_set_power(None, True))
    assert sent == ["setstate S_Off", "setstate S_Heat"]
