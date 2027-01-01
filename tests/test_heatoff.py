"""Power state handling for the Wi-Fi CLI path: S_HEATOFF (#21) and +MENU suffixes (#29)."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest


_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "fellow_stagg" / "kettle_http.py"
_spec = importlib.util.spec_from_file_location("fellow_stagg_kettle_http", _PATH)
kh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kh)
K = kh.KettleHttpClient if hasattr(kh, "KettleHttpClient") else next(
    v for v in vars(kh).values() if isinstance(v, type) and hasattr(v, "async_set_power"))


@pytest.mark.parametrize("mode,power,hold", [
    ("S_OFF", False, False), ("S_HEATOFF", False, False), ("S_HEAT", True, False),
    ("S_HOLD", True, True), ("S_STANDBY", True, False), (None, None, None),
    ("S_OFF+MENU", False, False), ("S_HEATOFF+MENU", False, False),
    ("S_HEAT+MENU", True, False), ("S_HOLD+MENU", True, True),
])
def test_parse_power_and_hold(mode, power, hold):
    assert K._parse_power(mode) is power
    assert K._parse_hold(mode) is hold


@pytest.mark.parametrize("suffix", ["", "+MENU"])
@pytest.mark.parametrize("modes,power_on,expected", [
    (["S_HEATOFF", "S_OFF", "S_HEAT"], True, ["setstate S_Off", "setstate S_Heat"]),
    (["S_OFF", "S_HEAT"], True, ["setstate S_Heat"]),
    (["S_HEAT", "S_OFF"], False, ["setstate S_Off"]),
    (["S_OFF"], False, []),
])
def test_power_commands(modes, power_on, expected, suffix):
    """From an expired hold, switching on goes through S_OFF first."""
    # The last state repeats, as on a kettle that stays in it.
    sent, states = [], iter([mode + suffix for mode in modes] + [modes[-1] + suffix] * 10)
    client = K.__new__(K)
    client._write_lock = asyncio.Lock()

    async def cli(_session, cmd):
        if cmd == "state":
            return f"mode={next(states)}"
        sent.append(cmd)
        return ""

    client._cli_command = cli
    asyncio.run(client.async_set_power(None, power_on))
    assert sent == expected
