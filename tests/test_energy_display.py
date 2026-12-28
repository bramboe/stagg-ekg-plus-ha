"""Clock-off window and wake-up with a simulated kettle and clock. No real network or BLE."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.fellow_stagg import energy_display as ed

STANDBY = {"power": False, "lifted": False, "target_temp": 93.0, "clock_mode": 2}


class Rig:
    def __init__(self, stored=None, **state):
        self.now, self.hour, self.writes, self.offline = 10000.0, 23, [], False
        self.state, self.tasks, self.disk = {**STANDBY, **state}, [], dict(stored or {})
        store = Mock(async_load=AsyncMock(return_value=stored), async_save=AsyncMock(side_effect=self.disk.update))
        kettle = SimpleNamespace(async_set_clock_mode=self.write, async_read_preferences=self.read)
        self.coordinator = SimpleNamespace(
            hass=None, session=None, kettle=kettle, data=dict(self.state), last_update_success=True,
            async_update_listeners=Mock(), async_request_refresh=self.refresh)
        entry = SimpleNamespace(entry_id="test", async_create_background_task=lambda hass, coro, name:
                                self.tasks.append(asyncio.create_task(coro)))
        with patch.object(ed, "energy_display_store", return_value=store):
            self.display = ed.EnergyDisplay(self.coordinator, entry)

    async def write(self, session, mode):
        self.writes.append(mode)
        if self.offline:
            raise ConnectionError
        self.state["clock_mode"] = mode

    async def read(self, session):
        return dict(self.state)

    async def refresh(self):
        self.coordinator.data = dict(self.state)
        self.display.evaluate()

    async def tick(self, seconds=0, **state):
        self.now += seconds
        self.state.update(state)
        await self.refresh()
        while self.tasks:
            await self.tasks.pop(0)

    async def sleep(self):
        self.display.set_enabled(True)
        await self.tick(599)
        assert self.writes == []
        await self.tick(2)
        assert self.writes == [0] and self.disk["saved_clock_mode"] == 2


@contextmanager
def clock(rig):
    with patch.object(ed, "monotonic", lambda: rig.now), \
         patch.object(ed.dt_util, "now", lambda: datetime(2026, 1, 1, rig.hour, 30)):
        rig.display._last_activity = rig.now
        yield


def run(scenario, **kwargs):
    async def main():
        rig = Rig(**kwargs)
        with clock(rig):
            await rig.display.async_load()
            await scenario(rig)
    asyncio.run(main())


def test_window():
    night = (time(22), time(7))
    assert ed.in_window(time(22), *night) and ed.in_window(time(3), *night)
    assert not ed.in_window(time(7), *night) and not ed.in_window(time(12), *night)
    assert ed.in_window(time(12), time(9), time(17)) and not ed.in_window(time(18), time(9), time(17))
    assert ed.in_window(time(1), time(22), time(22))


@pytest.mark.parametrize("use", [{"lifted": True}, {"power": True}, {"target_temp": 80.0}])
def test_use_restores_clock(use):
    async def scenario(rig):
        await rig.sleep()
        await rig.tick(1, **use)
        assert rig.writes == [0, 2] and rig.disk["saved_clock_mode"] is None
    run(scenario)


def test_stays_on_while_lifted_then_sleeps_again():
    async def scenario(rig):
        await rig.sleep()
        await rig.tick(1, lifted=True)
        await rig.tick(9999)
        assert rig.writes == [0, 2]
        await rig.tick(1, lifted=False)
        await rig.tick(601)
        assert rig.writes == [0, 2, 0]
    run(scenario)


def test_window_end_and_switch_off_restore_clock():
    async def morning(rig):
        await rig.sleep()
        rig.hour = 7
        await rig.tick(1)
        assert rig.writes == [0, 2]

    async def disabled(rig):
        await rig.sleep()
        rig.display.set_enabled(False)
        await rig.tick(1)
        assert rig.writes == [0, 2]
    run(morning)
    run(disabled)


def test_nothing_written_when_disabled_outside_window_or_clock_already_off():
    async def disabled(rig):
        await rig.tick(9999)
        assert rig.writes == []

    async def daytime(rig):
        rig.hour = 12
        rig.display.set_enabled(True)
        await rig.tick(9999)
        assert rig.writes == []

    async def clock_off(rig):
        rig.display.set_enabled(True)
        await rig.tick(9999)
        rig.hour = 12
        await rig.tick(1)
        assert rig.writes == []
    run(disabled)
    run(daytime)
    run(clock_off, clock_mode=0)


def test_failed_wake_is_retried_even_after_kettle_is_put_back():
    async def scenario(rig):
        await rig.sleep()
        rig.offline = True
        await rig.tick(1, lifted=True)
        rig.offline = False
        await rig.tick(1, lifted=False)
        assert rig.writes == [0, 2]
        await rig.tick(15)
        assert rig.writes == [0, 2, 2] and rig.state["clock_mode"] == 2
    run(scenario)


def test_lift_during_the_clock_off_write_wakes_at_once():
    async def scenario(rig):
        rig.display.set_enabled(True)
        original = rig.write

        async def lifted_meanwhile(session, mode):
            await original(session, mode)
            if mode == 0:
                rig.state["lifted"] = True
        rig.coordinator.kettle.async_set_clock_mode = lifted_meanwhile
        await rig.tick(601)
        assert rig.writes == [0, 2]
    run(scenario)


def test_user_choice_wins():
    async def at_kettle(rig):
        await rig.sleep()
        await rig.tick(1, clock_mode=1)
        assert rig.writes == [0] and rig.disk["saved_clock_mode"] is None

    async def in_home_assistant(rig):
        await rig.sleep()
        await rig.display.async_clock_mode_chosen()
        rig.hour = 12
        await rig.tick(1)
        assert rig.writes == [0]
    run(at_kettle)
    run(in_home_assistant)


def test_restart_while_off_keeps_clock_to_restore():
    async def scenario(rig):
        rig.display.enabled = True
        await rig.tick(1)
        assert rig.writes == []
        rig.hour = 8
        await rig.tick(1)
        assert rig.writes == [2]
    run(scenario, stored={"saved_clock_mode": 2}, clock_mode=0)


def test_adopts_clock_saved_by_earlier_beta():
    async def scenario(rig):
        rig.hour = 12
        await rig.display.async_adopt(1)
        rig.display.enabled = True
        await rig.tick(1)
        assert rig.writes == [1]
    run(scenario, clock_mode=0)
