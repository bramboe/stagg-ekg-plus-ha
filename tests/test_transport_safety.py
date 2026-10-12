"""Hardware-independent replay, disconnect, capability and legacy regressions."""
import asyncio
import struct
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

from stagg_test import kettle_ble
from stagg_test.kettle_ble import KettleBleClient
from stagg_test.kettle_http import KettleHttpClient
from stagg_test.protocol import (
    B1, B4, B5, B6, B7, CommandUncertain, ProtocolError, UnsupportedCapability,
    decode_settings, decode_status, temperature_payload, units_payload,
)
from stagg_test.transport import KettleTransport
from stagg_test.native_http import NativeHttpClient

LIVE_SETTINGS = bytes.fromhex("f7 17 00 00 64 80 c0 80 00 00 1b 0a 01 1e 00 00 39")


def frame(sequence, state=0):
    raw = bytearray(16)
    struct.pack_into("<H", raw, 4, sequence)
    raw[6] = state
    return bytes(raw)


class FakeBle:
    def __init__(self, state=0, firmware=b"1.2.26\0"):
        self.services = SimpleNamespace(get_characteristic=lambda char: SimpleNamespace(properties=["read", "write", "notify"]))
        self.state = state
        self.seq = 0
        self.firmware = firmware
        self.settings = LIVE_SETTINGS
        self.is_connected = True
        self.writes = []
        self.callbacks = {}
        self.fail_write = False
        self.change_power = True
        self.task = None
        self.on_disconnect = None
        self.silent = False

    async def read_gatt_char(self, char):
        return self.firmware if char == B7 else self.settings

    async def start_notify(self, char, callback):
        self.callbacks[char] = callback
        if char == B1:
            async def stream():
                while self.is_connected:
                    await asyncio.sleep(0.001)
                    if not self.silent:
                        self.seq += 1
                        callback(char, frame(self.seq, self.state))
            self.task = asyncio.create_task(stream())

    async def write_gatt_char(self, char, payload, response=True):
        self.writes.append((char, payload))
        if char == B6:
            if self.fail_write:
                raise TimeoutError("Write outcome unknown")
            if self.change_power:
                self.state = 5 if self.state == 0 else 0
        if char == B5:
            raw = bytearray(self.settings)
            mask = int.from_bytes(payload[:2], "little")
            if mask & 2:
                raw[4:6] = payload[4:6]
            if mask & 0x100:
                old = int.from_bytes(raw[:2], "little")
                struct.pack_into("<H", raw, 0, (old & ~0x200) | (mask & 0x200))
            self.settings = bytes(raw)

    async def disconnect(self):
        self.is_connected = False
        if self.task:
            self.task.cancel()
        if self.on_disconnect:
            self.on_disconnect(self)


def make_ble(fake):
    async def connect(disconnected):
        fake.on_disconnect = disconnected
        return fake
    return KettleBleClient(connect)


@pytest.fixture(autouse=True)
def short_deadlines(monkeypatch):
    monkeypatch.setattr(kettle_ble, "STATE_TIMEOUT", 0.05)
    monkeypatch.setattr(kettle_ble, "TRANSITION_TIMEOUT", 0.05)


def test_live_settings_and_exact_payloads():
    assert decode_settings(LIVE_SETTINGS)["target_temp"] == 50
    assert decode_settings(LIVE_SETTINGS)["units"] == "C"
    assert temperature_payload(75).hex() == "0200000096800000000000000000000000"
    assert units_payload("F") == bytes.fromhex("0001") + bytes(15)
    assert units_payload("C") == bytes.fromhex("0003") + bytes(15)
    fahrenheit = bytearray(LIVE_SETTINGS)
    fahrenheit[4:6] = struct.pack("<H", 104)
    assert decode_settings(fahrenheit)["target_temp"] == 40


@pytest.mark.parametrize("raw", [b"", bytes(17), bytes(16), b"x" * 18])
def test_reject_invalid_settings(raw):
    with pytest.raises(ProtocolError):
        decode_settings(raw)


@pytest.mark.parametrize("temp", [float("nan"), float("inf"), 39, 101])
def test_reject_invalid_target(temp):
    with pytest.raises(ValueError):
        temperature_payload(temp)


def test_b1_state_unknown_and_invalid_records():
    assert decode_status(frame(921, 5))["mode"] == "S_HEAT"
    assert decode_status(frame(924, 0))["power"] is False
    assert decode_status(frame(1, 18))["power"] is None
    with pytest.raises(ProtocolError):
        decode_status(bytes(16))


def test_ble_power_serialized_idempotent_and_verified():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        await asyncio.gather(ble.async_set_power(None, True), ble.async_set_power(None, True))
        assert ble.data["power"] is True
        assert [x for x in fake.writes if x[0] == B6] == [(B6, b"2\n")]
        await ble.async_set_power(None, False)
        assert ble.data["power"] is False
        assert len([x for x in fake.writes if x[0] == B6]) == 2
        interval = [payload for char, payload in fake.writes if char == B4]
        assert struct.unpack("<HHI", interval[0])[:2] == (0, 0)
        assert interval[1] == bytes.fromhex("03000100f4010000")  # 500 ms status interval
        await ble.async_close()
        assert not fake.is_connected
    asyncio.run(run())


@pytest.mark.parametrize("initial,want", [(1, False), (8, False), (18, False), (8, True), (18, True)])
def test_unvalidated_source_state_never_toggles(initial, want):
    async def run():
        fake = FakeBle(initial)
        ble = make_ble(fake)
        await ble.async_poll()
        with pytest.raises(UnsupportedCapability):
            await ble.async_set_power(None, want)
        assert not any(char == B6 for char, _ in fake.writes)
        await ble.async_close()
    asyncio.run(run())


def test_no_new_notification_means_no_power_write():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        fake.silent = True
        with pytest.raises(TimeoutError):
            await ble.async_set_power(None, True)
        assert not any(char == B6 for char, _ in fake.writes)
        await ble.async_close()
    asyncio.run(run())


@pytest.mark.parametrize("fail_write", [True, False])
def test_uncertain_power_replays_after_fresh_recheck(fail_write):
    async def run():
        fake = FakeBle()
        fake.fail_write = fail_write
        fake.change_power = False
        ble = make_ble(fake)
        await ble.async_poll()
        with pytest.raises(CommandUncertain):
            await ble.async_set_power(None, True)
        # The kettle never reached the requested state, so a retry re-reads a fresh state and
        # toggles again instead of being blocked forever by the first uncertain result.
        with pytest.raises(CommandUncertain):
            await ble.async_set_power(None, True)
        assert len([x for x in fake.writes if x[0] == B6]) == 2
        await ble.async_close()
    asyncio.run(run())


def test_duplicates_disconnect_and_old_callbacks_invalidate_state():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        fake.silent = True
        previous = ble._received_at
        generation = ble._generation
        ble._notify(generation, B1, frame(ble._sequence, 5))
        assert ble._received_at == previous
        await fake.disconnect()
        ble._notify(generation, B1, frame(999, 5))
        assert not ble.fresh
        assert ble._received_at == 0
        await ble.async_close()
    asyncio.run(run())


def test_sequence_wrap_and_malformed_frame():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        fake.silent = True
        ble._sequence = 65535
        ble._notify(ble._generation, B1, frame(0, 5))
        assert ble._sequence == 0
        assert ble.data["power"] is True
        ble._notify(ble._generation, B1, b"bad")
        assert not ble.fresh
        await ble.async_close()
    asyncio.run(run())


def test_ble_settings_and_unknown_firmware_gate():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        await ble.async_set_temperature(None, 75)
        await ble.async_set_units(None, "F")
        assert ble.data["target_temp"] == 75
        assert ble.data["units"] == "F"
        assert not any(char == B6 for char, _ in fake.writes)
        await ble.async_close()
        fake = FakeBle(firmware=b"1.2.99")
        ble = make_ble(fake)
        await ble.async_poll()
        with pytest.raises(UnsupportedCapability):
            await ble.async_set_temperature(None, 75)
        assert fake.writes == []
        await ble.async_close()
    asyncio.run(run())


def test_ble_only_has_no_http_even_with_stored_url():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        transport = KettleTransport("ble", "http://must-not-be-used", ble)
        assert transport.native is None and transport.legacy is None
        data = await transport.async_poll(object())
        assert data["backend"] == "ble"
        assert await transport.async_get_partitions(object()) is None
        await transport.async_set_temperature(object(), 75)
        with pytest.raises(UnsupportedCapability):
            await transport._cli_command(object(), "state")
        await transport.async_close()
    asyncio.run(run())


def test_legacy_preferred_and_full_feature_delegation():
    async def run():
        transport = KettleTransport("wifi", "http://kettle")
        transport.legacy.async_poll = AsyncMock(return_value={"mode": "S_OFF", "power": False, "cli_muted": False, "boil": True})
        transport.native.async_poll = AsyncMock(side_effect=AssertionError("Native API must not replace usable CLI"))
        transport.legacy.async_set_boil = AsyncMock()
        assert (await transport.async_poll(None))["backend"] == "legacy_cli"
        await transport.async_set_boil(None, True)
        transport.legacy.async_set_boil.assert_awaited_once_with(None, True)
    asyncio.run(run())


def test_native_fallback_and_power_capability():
    async def run():
        transport = KettleTransport("wifi", "http://kettle")
        transport.legacy.async_poll = AsyncMock(return_value={"cli_muted": True})
        transport.native.async_poll = AsyncMock(return_value={"backend": "native_http", "mode": "S_OFF"})
        assert (await transport.async_poll(None))["backend"] == "native_http"
        with pytest.raises(UnsupportedCapability):
            await transport.async_set_power(None, True)
        with pytest.raises(ValueError):
            await transport.async_upload_firmware(None, b"image")
    asyncio.run(run())


def test_hybrid_does_not_fallback_after_ble_write_failure():
    async def run():
        fake = FakeBle()
        fake.fail_write = True
        ble = make_ble(fake)
        await ble.async_poll()
        transport = KettleTransport("auto", "http://kettle", ble)
        transport.http_backend = "legacy_cli"
        transport.legacy.async_set_power = AsyncMock()
        with pytest.raises(CommandUncertain):
            await transport.async_set_power(None, True)
        transport.legacy.async_set_power.assert_not_awaited()
        await transport.async_close()
    asyncio.run(run())


def test_legacy_units_never_restart_heat_and_power_readback():
    async def run():
        client = KettleHttpClient("http://kettle")
        client._cli_command = AsyncMock(side_effect=["OK", "mode=S_Heat units=0"])
        await client.async_set_units_safe(None, "F", "S_Heat")
        assert [call.args[1] for call in client._cli_command.await_args_list] == ["setunitsf", "state"]
        client._cli_command = AsyncMock(side_effect=["mode=S_Off", "OK", "mode=S_Heat"])
        await client.async_set_power(None, True)
        assert [call.args[1] for call in client._cli_command.await_args_list] == ["state", "setstate S_Heat", "state"]
    asyncio.run(run())


def test_legacy_temperature_quantization_preserved():
    async def run():
        client = KettleHttpClient("http://kettle")
        client._cli_command = AsyncMock(side_effect=["OK", "temprT=167 F mode=S_Off"])
        await client.async_set_temperature(None, 75)
        assert client._cli_command.await_args_list[0].args[1] == "setsetting settempr 167"
    asyncio.run(run())


def test_cli_encoding_and_url_restrictions():
    assert KettleHttpClient._encode_cli_command("state&cmd=reset\n") == "state%26cmd%3Dreset%0A"
    for url in ["http://user:password@host", "http://host?cmd=reset", "http://host/#reset", "ftp://host", "http://host/wrong"]:
        with pytest.raises(ValueError):
            KettleHttpClient(url)


class Response:
    def __init__(self, raw=None, data=None):
        self.raw = raw
        self.data = data
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        pass
    def raise_for_status(self):
        pass
    async def read(self):
        return self.raw
    async def json(self):
        return self.data
    async def text(self):
        import json
        return json.dumps(self.data)


class Session:
    def __init__(self):
        self.posts = []
        self.settings = LIVE_SETTINGS
    def get(self, url, **kwargs):
        if url.endswith("temp"):
            return Response(data={"temp": 37.82, "temp_set": 50, "state": "S_Off", "pwm": 0})
        return Response(raw=self.settings)
    def post(self, url, data, **kwargs):
        self.posts.append((url, data))
        settings = bytearray(self.settings)
        if data[0] & 2:
            settings[4:6] = data[4:6]
        self.settings = bytes(settings)
        return Response(raw=b"OK")


def test_native_read_and_verified_setpoint_single_post():
    async def run():
        client = NativeHttpClient("http://kettle/")
        session = Session()
        data = await client.async_poll(session)
        assert data["current_temp"] == 37.82
        assert data["power"] is False
        await client.async_set_temperature(session, 75)
        assert len(session.posts) == 1
        assert decode_settings(session.settings)["target_temp"] == 75
    asyncio.run(run())


def test_native_unknown_result_never_reposts():
    async def run():
        client = NativeHttpClient("http://kettle/")
        session = Session()
        def failed(url, data, **kwargs):
            session.posts.append((url, data))
            raise TimeoutError()
        session.post = failed
        with pytest.raises(CommandUncertain):
            await client.async_set_temperature(session, 75)
        assert len(session.posts) == 1
    asyncio.run(run())


def test_live_b1_temperature_formula_from_firmware():
    raw = bytes.fromhex("b9 d7 cb 02 99 00 00 0d 39 65 66 00 03 04 64 f6")
    assert decode_status(raw)["current_temp"] == pytest.approx(52.7)
    invalid = bytearray(raw)
    invalid[12:14] = b"\0\0"
    assert decode_status(invalid)["current_temp"] is None
    # A disconnected probe (NaN temperature) means the kettle is lifted off its base.
    assert decode_status(invalid)["lifted"] is True
    assert decode_status(raw)["lifted"] is False


def test_wifi_only_ignores_ble_client():
    transport = KettleTransport("wifi", "http://kettle", object())
    assert transport.ble is None


def test_hybrid_uses_native_when_ble_firmware_is_read_only():
    async def run():
        fake = FakeBle(firmware=b"1.2.99")
        ble = make_ble(fake)
        await ble.async_poll()
        transport = KettleTransport("auto", "http://kettle", ble)
        transport.http_backend = "native_http"
        transport.native.async_set_temperature = AsyncMock()
        await transport.async_set_temperature(None, 75)
        transport.native.async_set_temperature.assert_awaited_once_with(None, 75)
        assert fake.writes == []
        await transport.async_close()
    asyncio.run(run())


def test_stale_ble_snapshot_cannot_be_returned_as_live():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        fake.silent = True
        ble._received_at -= 10
        transport = KettleTransport("ble", ble=ble)
        assert transport.live_data() is None
        await transport.async_close()
    asyncio.run(run())


def test_missing_gatt_status_capability_stops_before_any_write():
    async def run():
        fake = FakeBle()
        fake.services = SimpleNamespace(get_characteristic=lambda char: None)
        ble = make_ble(fake)
        with pytest.raises(UnsupportedCapability):
            await ble.async_poll()
        assert fake.writes == []
        assert not fake.is_connected
    asyncio.run(run())


def test_legacy_setting_readback_mismatch_is_not_rewritten():
    async def run():
        transport = KettleTransport("wifi", "http://kettle")
        transport.http_backend = "legacy_cli"
        transport.legacy.async_set_boil = AsyncMock()
        transport.legacy.async_poll = AsyncMock(return_value={"boil": False})
        with pytest.raises(CommandUncertain):
            await transport.async_set_boil(None, True)
        transport.legacy.async_set_boil.assert_awaited_once_with(None, True)
    asyncio.run(run())


def test_settings_capability_independent_of_power_characteristic():
    async def run():
        fake = FakeBle()
        fake.services = SimpleNamespace(get_characteristic=lambda char: None if char == B6 else SimpleNamespace(properties=["read", "write", "notify"]))
        ble = make_ble(fake)
        await ble.async_poll()
        assert ble.supports_settings and not ble.supports_power
        await ble.async_set_temperature(None, 75)
        with pytest.raises(UnsupportedCapability):
            await ble.async_set_power(None, True)
        assert not any(char == B6 for char, _ in fake.writes)
        await ble.async_close()
    asyncio.run(run())


def test_hybrid_supplementary_http_interval_and_ble_loss_fallback():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        transport = KettleTransport("auto", "http://kettle", ble)
        transport.legacy.async_poll = AsyncMock(return_value={"mode": "S_OFF", "cli_muted": False})
        await transport.async_poll(None)
        await transport.async_poll(None)
        assert transport.legacy.async_poll.await_count == 1
        await fake.disconnect()
        ble.async_poll = AsyncMock(side_effect=ConnectionError("offline"))
        assert (await transport.async_poll(None))["backend"] == "legacy_cli"
        assert transport.legacy.async_poll.await_count == 2
        await transport.async_close()
    asyncio.run(run())


def test_hostname_ending_in_cli_is_not_a_cli_path():
    client = KettleHttpClient("http://mycli")
    assert client._cli_url == "http://mycli/cli"
    assert client._root_url == "http://mycli/"


def test_ble_settings_snapshot_is_read_only_and_rejects_stale_connection():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        transport = KettleTransport("ble", "http://must-not-be-used", ble)
        before = list(fake.writes)
        snapshot = await transport.async_get_settings_snapshot(None)
        assert bytes.fromhex(snapshot["settings_hex"]) == LIVE_SETTINGS
        assert snapshot["firmware"] == "1.2.26"
        assert snapshot["decoded"]["units"] == "C"
        assert fake.writes == before
        assert transport.legacy is None
        await fake.disconnect()
        with pytest.raises(UnsupportedCapability):
            await transport.async_get_settings_snapshot(None)
        assert fake.writes == before
        await ble.async_close()
    asyncio.run(run())


@pytest.mark.parametrize("method,args,command,settings", [
    ("async_set_hold_duration", (30,), "setsetting hold 30", "hold=30"),
    ("async_set_language", (1,), "setsetting language 1", "language=1"),
    ("async_set_boil", (True,), "setsetting boil 1", "boil=1"),
    ("async_set_chime", (False,), "setsetting chime 0", "chime=0"),
    ("async_set_altitude", (100,), "setaltitudem 100", "altitude=100 m"),
    ("async_set_clock_mode", (1,), "setdigital", "clockmode=1"),
    ("async_set_clock_mode", (2,), "setanalog", "clockmode=2"),
    ("async_set_schedule_temperature", (90,), "setsetting schtempr 194", "schtempr=194"),
    ("async_set_schedule_time", (8, 30), "setsetting schtime 2078", "schtime=8:30"),
    ("async_set_schedule_repeat", (1,), "setsetting Repeat_sched 1", "Repeat_sched=1"),
    ("async_set_schedon", (2,), "setsetting schedon 2", "schedon=2"),
    ("async_set_schedule_mode", ("daily",), "setsetting schedon 2", "schedon=2"),
    ("async_set_schedule_enabled", (False,), "setsetting schedon 0", "schedon=0"),
    ("async_set_clock", (7, 5, 0), "setclock 7 5 0", ""),
])
def test_legacy_controls_keep_command_and_actual_parser_readback(method, args, command, settings):
    async def run():
        transport = KettleTransport("wifi", "http://kettle")
        transport.http_backend = "legacy_cli"
        async def reply(session, cmd):
            if cmd == "state":
                return "mode=S_Off units=1 clock=07:05 tempr=20 C temprT=90 C nw=0"
            if cmd == "prtsettings":
                return settings
            return "OK"
        transport.legacy._cli_command = AsyncMock(side_effect=reply)
        await getattr(transport, method)(None, *args)
        calls = [call.args[1] for call in transport.legacy._cli_command.await_args_list]
        assert calls == [command, "state", "prtsettings"]
    asyncio.run(run())


@pytest.mark.parametrize("blocked,command", [(True, "setsetting otadis 1"), (False, "setsetting otadis 0")])
def test_block_auto_update_is_fire_and_forget(blocked, command):
    # otadis has no readback (muted CLI on 1.2.x), so it sends exactly one command and no poll.
    async def run():
        transport = KettleTransport("wifi", "http://kettle")
        transport.http_backend = "legacy_cli"
        transport.legacy._cli_command = AsyncMock(return_value="")
        await transport.async_block_auto_update(None, blocked)
        calls = [c.args[1] for c in transport.legacy._cli_command.await_args_list]
        assert calls == [command]
    asyncio.run(run())


@pytest.mark.parametrize("hex_frame,key,value", [
    ("f7 17 00 00 a4 80 c0 80 00 00 1d 0c 02 1e 00 00 44", "clock_mode", 2),
    ("f7 17 00 00 a4 80 c0 80 00 00 1d 0c 01 1e 00 00 45", "clock_mode", 1),
    ("f7 17 00 00 a4 80 c0 80 00 00 1d 0c 01 0f 00 00 46", "hold_minutes", 15),
    ("f7 17 00 00 a4 80 c0 80 00 00 1e 0c 01 3c 00 00 47", "hold_minutes", 60),
    ("f7 17 00 00 a4 80 c0 80 00 00 1f 0c 01 1e 00 01 49", "language", 1),
    ("f7 17 00 00 a4 80 c0 80 00 00 22 0c 01 1e 0a 00 4e", "chime_level", 10),
    ("f7 17 00 00 a4 80 c0 80 00 00 22 0c 01 1e 00 00 4f", "chime", False),
    ("f7 1f 00 00 a4 80 c0 80 00 00 23 0c 01 1e 00 00 50", "boil", True),
    ("f7 17 00 00 a4 80 c0 80 00 00 24 0c 02 1e 00 00 54", "boil", False),
])
def test_user_hardware_settings_captures(hex_frame, key, value):
    assert decode_settings(bytes.fromhex(hex_frame))[key] == value


@pytest.mark.parametrize("method,value,payload_hex,result_hex", [
    ("async_set_altitude", 120, "01 00 78 80 00 00 00 00 00 00 00 00 00 00 00 00 00", "ff 17 78 80 50 80 c1 80 00 00 38 0f 01 1e 00 00 af"),
    ("async_set_altitude", 0, "01 00 00 80 00 00 00 00 00 00 00 00 00 00 00 00 00", "ff 17 00 80 51 80 c1 80 00 00 39 0f 01 1e 00 00 b1"),
    ("async_set_clock_mode", 2, "20 00 00 00 00 00 00 00 00 00 00 00 02 00 00 00 00", "f7 17 00 00 a4 80 c0 80 00 00 24 0c 02 1e 00 00 54"),
    ("async_set_hold_duration", 15, "40 00 00 00 00 00 00 00 00 00 00 00 00 0f 00 00 00", "f7 17 00 00 a4 80 c0 80 00 00 24 0c 01 0f 00 00 54"),
    ("async_set_chime_level", 10, "80 00 00 00 00 00 00 00 00 00 00 00 00 00 0a 00 00", "f7 17 00 00 a4 80 c0 80 00 00 24 0c 01 1e 0a 00 54"),
    ("async_set_language", 1, "00 10 00 00 00 00 00 00 00 00 00 00 00 00 00 01 00", "f7 17 00 00 a4 80 c0 80 00 00 24 0c 01 1e 00 01 54"),
    ("async_set_boil", True, "00 0c 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00", "f7 1f 00 00 a4 80 c0 80 00 00 24 0c 01 1e 00 00 54"),
    ("async_set_chime", False, "80 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00", "f7 17 00 00 a4 80 c0 80 00 00 24 0c 01 1e 00 00 54"),
])
@pytest.mark.parametrize("backend", ["ble", "native_http"])
def test_selective_preference_writes_verified_without_power_command(method, value, payload_hex, result_hex, backend):
    async def run():
        expected_payload = bytes.fromhex(payload_hex)
        if backend == "ble":
            fake = FakeBle()
            ble = make_ble(fake)
            await ble.async_poll()
            original = fake.write_gatt_char
            async def write(char, payload, response=True):
                await original(char, payload, response)
                if char == B5:
                    assert payload == expected_payload
                    fake.settings = bytes.fromhex(result_hex)
            fake.write_gatt_char = write
            transport = KettleTransport("ble", ble=ble)
            before = len(fake.writes)
            await getattr(transport, method)(None, value)
            assert fake.writes[before:] == [(B5, expected_payload)]
            assert transport.supports_preferences
            await transport.async_close()
        else:
            session = Session()
            def post(url, data, **kwargs):
                session.posts.append((url, data))
                session.settings = bytes.fromhex(result_hex)
                return Response(raw=b"OK")
            session.post = post
            transport = KettleTransport("wifi", "http://kettle")
            transport.http_backend = "native_http"
            await getattr(transport, method)(session, value)
            assert session.posts == [("http://kettle/api?i=0,p=0,d=0,t=3,s=1", expected_payload)]
    asyncio.run(run())


def test_preference_delayed_readback_does_not_rewrite():
    async def run():
        client = NativeHttpClient("http://kettle/")
        session = Session()
        old = LIVE_SETTINGS
        changed = bytes.fromhex("f7 17 00 00 a4 80 c0 80 00 00 24 0c 02 1e 00 00 54")
        reads = 0
        def get(url, **kwargs):
            nonlocal reads
            reads += 1
            return Response(raw=old if reads <= 4 else changed)
        session.get = get
        await client.async_set_clock_mode(session, 2)
        assert reads == 5
        assert len(session.posts) == 1
    asyncio.run(run())


def test_live_trace_is_bounded_and_excludes_identity_characteristics():
    from stagg_test.ble_trace import BleTrace
    trace = BleTrace()
    trace.start(60)
    for _ in range(305):
        trace.record(B1, frame(1), "notification")
    trace.record(B7, b"private-identity!", "notification")
    trace.record(B5, b"invalid", "read")
    result = trace.result()
    assert len(result["frames"]) == 300
    assert result["dropped"] == 5
    assert all(event["characteristic"] == "B1" for event in result["frames"])
    trace.deadline = 0
    trace.record(B1, frame(2), "notification")
    assert not trace.active
    assert trace.reason == "duration_elapsed"


def test_live_trace_records_reads_and_notifications_without_write_or_reconnect():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        transport = KettleTransport("ble", ble=ble)
        before = list(fake.writes)
        await transport.async_start_ble_trace(10)
        await asyncio.sleep(0.02)
        result = await transport.async_get_ble_trace(stop=False)
        assert result["active"]
        assert any(e["source"] == "read" and e["characteristic"] == "B5" for e in result["frames"])
        assert any(e["source"] == "notification" and e["characteristic"] == "B1" for e in result["frames"])
        with pytest.raises(UnsupportedCapability):
            await transport.async_start_ble_trace(10)
        stopped = await transport.async_get_ble_trace()
        assert not stopped["active"]
        assert ble._trace_task.done()
        assert fake.writes == before
        await fake.disconnect()
        with pytest.raises(UnsupportedCapability):
            await transport.async_start_ble_trace(10)
        await transport.async_close()
        assert not ble._trace.events
    asyncio.run(run())


@pytest.mark.parametrize("hex_frame,expected", [
    ("ff 17 78 80 50 80 c1 80 00 00 38 0f 01 1e 00 00 af", 120),
    ("ff 17 00 80 51 80 c1 80 00 00 39 0f 01 1e 00 00 b1", 0),
    ("f7 17 e8 03 64 80 c0 80 00 00 1b 0a 01 1e 00 00 39", 304.8),
])
def test_altitude_hardware_records_and_feet_conversion(hex_frame, expected):
    assert decode_settings(bytes.fromhex(hex_frame))["altitude_m"] == pytest.approx(expected)


@pytest.mark.parametrize("value", [True, "120", -30, 100, 3001, float("nan"), float("inf")])
def test_invalid_altitude_never_dispatches(value):
    async def run():
        client = NativeHttpClient("http://kettle/")
        client._write = AsyncMock()
        with pytest.raises(ValueError):
            await client.async_set_altitude(None, value)
        client._write.assert_not_awaited()
    asyncio.run(run())


def test_altitude_disconnect_is_uncertain_and_never_falls_back():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        original = fake.write_gatt_char
        async def write(char, payload, response=True):
            await original(char, payload, response)
            if char == B5:
                await fake.disconnect()
        fake.write_gatt_char = write
        transport = KettleTransport("auto", "http://kettle", ble=ble)
        transport.http_backend = "native_http"
        transport.native.async_set_altitude = AsyncMock()
        before = len(fake.writes)
        with pytest.raises(CommandUncertain):
            await transport.async_set_altitude(None, 120)
        assert fake.writes[before:] == [(B5, bytes.fromhex("01 00 78 80") + bytes(13))]
        transport.native.async_set_altitude.assert_not_awaited()
        await transport.async_close()
    asyncio.run(run())


def test_schedule_console_fragmented_capture_excludes_arbitrary_text():
    from stagg_test.schedule_probe import ScheduleConsoleCapture
    capture = ScheduleConsoleCapture()
    capture.feed(b"SSID private\nst: Repeat_sch")
    capture.feed(b"ed 1\nst: schedon 2\nst: schtime 4116\nst: schtempr 32948 2C\npassword secret\n")
    result = capture.result()
    assert result["settings"] == {"Repeat_sched": 1, "schedon": 2, "schtime": 4116, "schtempr": 32948}
    assert "private" not in str(result) and "secret" not in str(result)
    capture.feed(bytes(5000))
    assert capture.result()["captured_bytes"] == 4096
    assert capture.result()["truncated"]


@pytest.mark.parametrize("reply", [True, False])
def test_schedule_console_single_read_query_and_subscription_cleanup(monkeypatch, reply):
    async def run():
        monkeypatch.setattr(kettle_ble, "SCHEDULE_PROBE_SECONDS", 0.01)
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        fake.stop_notify = AsyncMock()
        def output():
            fake.callbacks[B6](B6, b"st: Repeat_sched 1\nst: schedon 2\n")
        async def write(char, payload, response=True):
            assert (char, payload, response) == (B6, b"prtsettings\n", True)
            fake.writes.append((char, payload))
            if reply:
                output()
        fake.write_gatt_char = write
        before = len(fake.writes)
        result = await ble.async_probe_schedule_console()
        assert fake.writes[before:] == [(B6, b"prtsettings\n")]
        assert result["status"] == "completed" and result["cleanup"] == "stopped"
        assert result["settings"] == ({"Repeat_sched": 1, "schedon": 2} if reply else {})
        assert fake.state == 0
        fake.stop_notify.assert_awaited_once_with(B6)
        output()  # A late callback after cleanup must not change the returned capture.
        assert result["notifications"] == int(reply)
        await ble.async_close()
    asyncio.run(run())


def test_schedule_console_no_notify_capability_sends_nothing():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        fake.services = SimpleNamespace(get_characteristic=lambda char: SimpleNamespace(properties=["write"]))
        before = list(fake.writes)
        with pytest.raises(UnsupportedCapability):
            await ble.async_probe_schedule_console()
        assert fake.writes == before
        await ble.async_close()
    asyncio.run(run())


def test_schedule_console_disconnect_does_not_reconnect_or_repeat(monkeypatch):
    async def run():
        monkeypatch.setattr(kettle_ble, "SCHEDULE_PROBE_SECONDS", 0.01)
        fake = FakeBle()
        ble = make_ble(fake)
        await ble.async_poll()
        ble._connect = AsyncMock()
        async def write(char, payload, response=True):
            fake.writes.append((char, payload))
            await fake.disconnect()
        fake.write_gatt_char = write
        before = len(fake.writes)
        result = await ble.async_probe_schedule_console()
        assert result["status"] == "connection_or_timeout_error"
        assert fake.writes[before:] == [(B6, b"prtsettings\n")]
        ble._connect.assert_not_awaited()
        await ble.async_close()
    asyncio.run(run())


def test_schedule_console_heating_state_is_rejected():
    async def run():
        fake = FakeBle(state=5)
        ble = make_ble(fake)
        await ble.async_poll()
        before = list(fake.writes)
        with pytest.raises(UnsupportedCapability):
            await ble.async_probe_schedule_console()
        assert fake.writes == before
        await ble.async_close()
    asyncio.run(run())


@pytest.mark.parametrize("raw,expected", [(bytes([192, 168, 20, 86])+b'\x00\x00PRIVATE_SSID', "http://192.168.20.86"), (bytes(4), None), (b'\x01\x02', None), (bytes([8, 8, 8, 8]), None), (bytes([127, 0, 0, 1]), None)])
def test_wifi_address_read_is_read_only_and_never_exports_ssid(raw, expected):
    async def run():
        ble = KettleBleClient(AsyncMock())
        ble.client = SimpleNamespace(is_connected=True, read_gatt_char=AsyncMock(return_value=raw), write_gatt_char=AsyncMock())
        ble._received_at = kettle_ble.monotonic()
        assert await ble.async_get_wifi_url() == expected
        ble.client.read_gatt_char.assert_awaited_once_with(B4)
        ble.client.write_gatt_char.assert_not_awaited()
        ble._connect.assert_not_awaited()
    asyncio.run(run())


def test_wifi_address_read_rejects_connection_change():
    async def run():
        ble = KettleBleClient(AsyncMock())
        async def read(_):
            ble._generation += 1
            return bytes([192, 168, 20, 86])
        ble.client = SimpleNamespace(is_connected=True, read_gatt_char=read)
        ble._received_at = kettle_ble.monotonic()
        with pytest.raises(ConnectionError):
            await ble.async_get_wifi_url()
    asyncio.run(run())


def test_ble_preferences_refresh_without_notifications_and_without_writes():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        try:
            await ble.async_poll()
            writes = list(fake.writes)
            changed = bytearray(fake.settings)
            changed[13] = 15
            fake.settings = bytes(changed)
            fake.read_gatt_char = AsyncMock(wraps=fake.read_gatt_char)
            assert (await ble.async_poll())["hold_minutes"] == 30
            fake.read_gatt_char.assert_not_awaited()
            ble._settings_received_at = kettle_ble.monotonic() - 31
            assert (await ble.async_poll())["hold_minutes"] == 15
            fake.read_gatt_char.assert_awaited_once_with(B5)
            assert ble.settings_error is None and ble.settings_age < 1
            assert fake.writes == writes
        finally:
            await ble.async_close()
    asyncio.run(run())


def test_failed_ble_preferences_refresh_is_unknown_backed_off_and_recovers():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        try:
            await ble.async_poll()
            writes = list(fake.writes)
            ble._settings_received_at = kettle_ble.monotonic() - 31
            fake.read_gatt_char = AsyncMock(side_effect=TimeoutError())
            data = await ble.async_poll()
            assert data["power"] is False and data["hold_minutes"] is None and data["target_temp"] is None
            assert ble.settings_error == "TimeoutError" and ble.settings_age is None
            await ble.async_poll()
            fake.read_gatt_char.assert_awaited_once_with(B5)
            ble._notify(ble._generation, B5, LIVE_SETTINGS)
            assert (await ble.async_poll())["hold_minutes"] == 30
            assert ble.settings_error is None
            assert fake.writes == writes
        finally:
            await ble.async_close()
    asyncio.run(run())


def test_failed_read_never_erases_newer_ble_settings_notification():
    async def run():
        fake = FakeBle()
        ble = make_ble(fake)
        try:
            await ble.async_poll()
            ble._settings_received_at = kettle_ble.monotonic() - 31
            async def read(_):
                changed = bytearray(LIVE_SETTINGS)
                changed[13] = 15
                ble._notify(ble._generation, B5, bytes(changed))
                raise TimeoutError()
            fake.read_gatt_char = AsyncMock(side_effect=read)
            assert (await ble.async_poll())["hold_minutes"] == 15
            assert ble.settings_error is None
        finally:
            await ble.async_close()
    asyncio.run(run())


def test_hold_off_is_serialized_verified_and_idempotent():
    async def run():
        fake = FakeBle(7)
        ble = make_ble(fake)
        await ble.async_poll()
        assert ble.data["mode"] == "S_HOLD"
        await asyncio.gather(ble.async_set_power(None, False), ble.async_set_power(None, False))
        assert ble.data["mode"] == "S_OFF"
        assert ble.data["power"] is False
        assert [item for item in fake.writes if item[0] == B6] == [(B6, b"2\n")]
        await ble.async_close()
    asyncio.run(run())


@pytest.mark.parametrize("fail_write", [False, True])
def test_uncertain_hold_off_replays_after_fresh_recheck(fail_write, monkeypatch):
    async def run():
        fake = FakeBle(7)
        fake.fail_write = fail_write
        fake.change_power = False
        ble = make_ble(fake)
        await ble.async_poll()
        monkeypatch.setattr(kettle_ble, "TRANSITION_TIMEOUT", 0.015)
        with pytest.raises(CommandUncertain):
            await ble.async_set_power(None, False)
        with pytest.raises(CommandUncertain):
            await ble.async_set_power(None, False)
        # Still heating after the first uncertain toggle, so the retry toggles again.
        assert [item for item in fake.writes if item[0] == B6] == [(B6, b"2\n"), (B6, b"2\n")]
        await ble.async_close()
    asyncio.run(run())


def test_hold_off_rechecks_actual_state_before_toggle():
    async def run():
        fake = FakeBle(7)
        ble = make_ble(fake)
        await ble.async_poll()
        assert ble.data["mode"] == "S_HOLD"
        fake.state = 0  # Physical button stopped it after the displayed Hold frame.
        await ble.async_set_power(None, False)
        assert ble.data["mode"] == "S_OFF"
        assert not any(char == B6 for char, _ in fake.writes)
        await ble.async_close()
    asyncio.run(run())


def test_power_diagnostics_capture_hold_off_without_extra_writes():
    async def run():
        fake = FakeBle(7)
        ble = make_ble(fake)
        await ble.async_poll()
        await ble.async_set_power(None, False)
        record = ble.power_diagnostics[-1]
        assert record["source_state"] == "S_HOLD"
        assert record["write_attempted"] and record["write_acknowledged"]
        assert record["outcome"] == "state_confirmed" and record["final_state"] == "S_OFF"
        assert record["observed_states"] == ["S_HOLD", "S_OFF"]
        assert record["pending_power"] is None
        assert [x for x in fake.writes if x[0] == B6] == [(B6, b"2\n")]
        for _ in range(7):
            await ble.async_set_power(None, False)
        assert len(ble.power_diagnostics) == 5
        assert ble.power_diagnostics[-1]["outcome"] == "already_in_requested_state"
        assert not ble.power_diagnostics[-1]["write_attempted"]
        assert [x for x in fake.writes if x[0] == B6] == [(B6, b"2\n")]
        await ble.async_close()
    asyncio.run(run())


@pytest.mark.parametrize("fail_write", [True, False])
def test_power_diagnostics_distinguish_uncertain_write_and_missing_state(fail_write, caplog):
    async def run():
        fake = FakeBle(7)
        fake.fail_write = fail_write
        fake.change_power = False
        ble = make_ble(fake)
        await ble.async_poll()
        with pytest.raises(CommandUncertain):
            await ble.async_set_power(None, False)
        record = ble.power_diagnostics[-1]
        assert record["write_attempted"]
        assert record["write_acknowledged"] is (not fail_write)
        assert record["stage"] == ("dispatch" if fail_write else "awaiting_state_confirmation")
        assert record["outcome"] == "uncertain" and record["cause"] == "TimeoutError"
        assert record["pending_power"] is False
        assert "BLE power request failed" in caplog.text
        await ble.async_close()
    asyncio.run(run())


def firmware_test_image():
    data = bytearray(0x400)
    data[0] = 0xe9
    struct.pack_into("<I", data, 0x20, 0xabcd5432)
    data[0x30:0x30+8] = b"1.1.75SS"
    data[0x50:0x50+12] = b"ekg-firmware"
    return bytes(data)


@pytest.mark.parametrize("power,muted", [(True, False), (None, False), (False, True)])
def test_legacy_firmware_rejects_nonstandby_or_muted_without_writes(power, muted):
    async def run():
        transport = KettleTransport("wifi", "http://example.test")
        transport.http_backend = "legacy_cli"
        transport.legacy.async_poll = AsyncMock(return_value={"power": power, "cli_muted": muted})
        transport.legacy.async_upload_firmware = AsyncMock()
        transport.legacy.async_set_boot_partition = AsyncMock()
        for command in (transport.async_upload_firmware(None, firmware_test_image()),
                        transport.async_switch_firmware(None, "ota_1")):
            with pytest.raises(UnsupportedCapability):
                await command
        transport.legacy.async_upload_firmware.assert_not_awaited()
        transport.legacy.async_set_boot_partition.assert_not_awaited()
    asyncio.run(run())


def test_legacy_firmware_upload_once_and_no_reset_or_retry_after_failure():
    async def run():
        transport = KettleTransport("wifi", "http://example.test")
        transport.http_backend = "legacy_cli"
        transport.legacy.async_poll = AsyncMock(return_value={"power": False})
        transport.legacy.async_upload_firmware = AsyncMock(side_effect=TimeoutError())
        transport.legacy.async_reset = AsyncMock()
        with pytest.raises(TimeoutError):
            await transport.async_upload_firmware(None, firmware_test_image())
        transport.legacy.async_upload_firmware.assert_awaited_once()
        transport.legacy.async_reset.assert_not_awaited()
        transport.legacy.async_upload_firmware.reset_mock()
        with pytest.raises(ValueError):
            await transport.async_upload_firmware(None, b"bad")
        transport.legacy.async_upload_firmware.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("target", ["ota_1", "ota_9", "factory"])
def test_legacy_firmware_switch_validates_slot_and_resets_once(target):
    async def run():
        transport = KettleTransport("wifi", "http://example.test")
        transport.http_backend = "legacy_cli"
        transport.legacy.async_poll = AsyncMock(return_value={"power": False})
        transport.legacy.async_get_partitions = AsyncMock(return_value={"running": "ota_0", "boot": "ota_1", "slots": {"ota_1": {"version": "1.1.75SSP", "state": "valid"}}})
        transport.legacy.async_set_boot_partition = AsyncMock()
        transport.legacy.async_reset = AsyncMock()
        if target == "ota_1":
            await transport.async_switch_firmware(None, target)
            transport.legacy.async_set_boot_partition.assert_awaited_once_with(None, target)
            transport.legacy.async_reset.assert_awaited_once_with(None)
        else:
            with pytest.raises(UnsupportedCapability):
                await transport.async_switch_firmware(None, target)
            transport.legacy.async_set_boot_partition.assert_not_awaited()
            transport.legacy.async_reset.assert_not_awaited()
    asyncio.run(run())


def test_unconfirmed_partition_selection_never_resets_or_retries():
    async def run():
        transport = KettleTransport("wifi", "http://example.test")
        transport.http_backend = "legacy_cli"
        transport.legacy.async_poll = AsyncMock(return_value={"power": False})
        transport.legacy.async_get_partitions = AsyncMock(return_value={"running": "ota_0", "boot": "ota_0", "slots": {"ota_1": {"version": "1.1.75SSP", "state": "valid"}}})
        transport.legacy.async_set_boot_partition = AsyncMock()
        transport.legacy.async_reset = AsyncMock()
        with pytest.raises(CommandUncertain, match="selection not confirmed"):
            await transport.async_switch_firmware(None, "ota_1")
        transport.legacy.async_set_boot_partition.assert_awaited_once()
        transport.legacy.async_reset.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("version,power,allowed", [("1.2.26", False, True), ("1.2.26", True, False), ("1.2.26", None, False), ("1.2.24", False, False)])
def test_native_firmware_upload_requires_verified_version_and_fresh_standby(version, power, allowed):
    async def run():
        transport = KettleTransport("wifi", "http://kettle")
        transport.http_backend = "native_http"
        transport.legacy.async_get_partitions = AsyncMock(return_value={"current_version": version})
        transport.native.async_poll = AsyncMock(return_value={"power": power})
        transport.legacy.async_upload_firmware = AsyncMock(return_value="accepted")
        if allowed:
            assert await transport.async_upload_firmware(None, firmware_test_image()) == "accepted"
            transport.legacy.async_upload_firmware.assert_awaited_once()
        else:
            with pytest.raises(UnsupportedCapability):
                await transport.async_upload_firmware(None, firmware_test_image())
            transport.legacy.async_upload_firmware.assert_not_awaited()
    asyncio.run(run())


def test_native_upload_timeout_is_not_retried_and_ble_has_no_upload_client():
    async def run():
        transport = KettleTransport("wifi", "http://kettle")
        transport.http_backend = "native_http"
        transport.legacy.async_get_partitions = AsyncMock(return_value={"current_version": "1.2.26"})
        transport.native.async_poll = AsyncMock(return_value={"power": False})
        transport.legacy.async_upload_firmware = AsyncMock(side_effect=TimeoutError)
        with pytest.raises(TimeoutError):
            await transport.async_upload_firmware(None, firmware_test_image())
        transport.legacy.async_upload_firmware.assert_awaited_once()
        ble = KettleTransport("ble", "http://kettle", ble=object())
        assert not ble.supports_firmware_upload and ble.legacy is None
        with pytest.raises(UnsupportedCapability):
            await ble.async_upload_firmware(None, firmware_test_image())
    asyncio.run(run())


def test_on_base_decoding_matches_live_nan_and_b1_probe_sentinel():
    from stagg_test.protocol import parse_native_status_json, decode_native_status
    lifted = parse_native_status_json('{"temp":nan,"temp_set":94.50,"state":"S_Off","pwm":-10,"timestamp":380275}')
    assert lifted["lifted"] is True and lifted["current_temp"] is None
    on_base = parse_native_status_json('{"temp":40.12,"temp_set":94.50,"state":"S_Off","pwm":-10}')
    assert on_base["lifted"] is False and on_base["current_temp"] == 40.12
    raw = bytearray.fromhex("b9 d7 cb 02 99 00 00 0d 39 65 66 00 03 04 64 f6")
    assert decode_status(raw)["lifted"] is False
    raw[12:14] = b"\0\0"
    assert decode_status(raw)["lifted"] is True
    assert decode_status(raw)["current_temp"] is None
    for value in (None, "nan", True, float("inf"), -1):
        with pytest.raises(ProtocolError):
            decode_native_status({"temp": value, "temp_set": 94.5, "state": "S_Off"})
    for body in ('{"temp":null,"temp_set":94.5,"state":"S_Off"}', '{"temp":30,"temp_set":nan,"state":"S_Off"}', '{"temp":nanxxx,"temp_set":94.5,"state":"S_Off"}'):
        with pytest.raises(ProtocolError):
            parse_native_status_json(body)


def test_native_poll_stays_available_when_kettle_is_lifted():
    async def run():
        session = Session()
        ordinary_get = session.get
        def get(url, **kwargs):
            if url.endswith("temp"):
                response = Response()
                response.text = AsyncMock(return_value='{"temp":nan,"temp_set":94.50,"state":"S_Off","pwm":-10,"timestamp":380275}')
                return response
            return ordinary_get(url, **kwargs)
        session.get = get
        transport = KettleTransport("wifi", "http://kettle")
        transport.http_backend = "native_http"
        data = await transport.async_poll(session)
        assert data["backend"] == "native_http"
        assert data["lifted"] is True and data["current_temp"] is None
        assert data["power"] is False
    asyncio.run(run())


@pytest.mark.parametrize("initial", [5, 7])
def test_brew_off_follows_up_once_after_fresh_active_reports(initial, monkeypatch):
    async def run():
        fake = FakeBle(initial)
        fake.change_power = False
        original = fake.write_gatt_char
        async def write(char, payload, response=True):
            await original(char, payload, response)
            if char == B6 and sum(c == B6 for c, _ in fake.writes) == 2:
                fake.state = 0
        fake.write_gatt_char = write
        monkeypatch.setattr(kettle_ble, "OFF_FOLLOWUP_DELAY", 0.008)
        ble = make_ble(fake)
        await ble.async_set_power(None, False)
        assert ble.data["mode"] == "S_OFF"
        assert ble.power_diagnostics[-1]["press_count"] == 2
        await ble.async_close()
    asyncio.run(run())


def test_off_followup_is_bounded_when_state_never_changes(monkeypatch):
    async def run():
        fake = FakeBle(5)
        fake.change_power = False
        monkeypatch.setattr(kettle_ble, "OFF_FOLLOWUP_DELAY", 0.008)
        ble = make_ble(fake)
        with pytest.raises(CommandUncertain):
            await ble.async_set_power(None, False)
        assert sum(c == B6 for c, _ in fake.writes) == 2
        await ble.async_close()
    asyncio.run(run())


def test_failed_off_write_never_sends_followup(monkeypatch):
    async def run():
        fake = FakeBle(5)
        fake.fail_write = True
        monkeypatch.setattr(kettle_ble, "OFF_FOLLOWUP_DELAY", 0)
        ble = make_ble(fake)
        with pytest.raises(CommandUncertain):
            await ble.async_set_power(None, False)
        assert sum(c == B6 for c, _ in fake.writes) == 1
        await ble.async_close()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["silent", "unknown", "disconnect"])
def test_off_followup_requires_current_supported_state(failure, monkeypatch):
    async def run():
        fake = FakeBle(5)
        fake.change_power = False
        original = fake.write_gatt_char
        async def write(char, payload, response=True):
            await original(char, payload, response)
            if char == B6:
                if failure == "silent":
                    fake.silent = True
                elif failure == "unknown":
                    fake.state = 42
                else:
                    fake.is_connected = False
        fake.write_gatt_char = write
        monkeypatch.setattr(kettle_ble, "OFF_FOLLOWUP_DELAY", 0.008)
        ble = make_ble(fake)
        with pytest.raises(CommandUncertain):
            await ble.async_set_power(None, False)
        assert sum(c == B6 for c, _ in fake.writes) == 1
        await ble.async_close()
    asyncio.run(run())


class BrickyBle(FakeBle):
    def __init__(self, *, lifted=True, reboot=True, rebase=False, fail_arm=False, firmware=b"1.2.26\0"):
        super().__init__(firmware=firmware)
        self.lifted, self.reboot, self.rebase, self.fail_arm = lifted, reboot, rebase, fail_arm

    async def start_notify(self, char, callback):
        if char != B1:
            return await super().start_notify(char, callback)
        def status(sender, raw):
            data = bytearray(raw)
            if not self.lifted:
                data[12:14] = (750).to_bytes(2, 'little')
            callback(sender, data)
        await super().start_notify(char, status)

    async def write_gatt_char(self, char, payload, response=True):
        if char != B6:
            return await super().write_gatt_char(char, payload, response=response)
        self.writes.append((char, payload))
        if payload == b"setsetting bricky 1\n":
            if self.fail_arm:
                raise TimeoutError('unknown setting write')
            if self.rebase:
                self.lifted = False
        elif payload == b"reset\n" and self.reboot:
            await self.disconnect()
            raise ConnectionError('reboot closed connection before ACK')


def test_bricky_ble_restart_and_no_wifi_fallback(monkeypatch):
    monkeypatch.setattr(kettle_ble, 'BRICKY_SAVE_DELAY', 0.005)
    async def run():
        fake = BrickyBle()
        ble = make_ble(fake)
        transport = KettleTransport('auto', 'http://192.0.2.1', ble)
        transport.legacy.async_set_bricky = AsyncMock()
        try:
            result = await transport.async_launch_bricky()
            assert result == {'outcome': 'restart_observed', 'game_confirmed': False}
            assert [p for c, p in fake.writes if c == B6] == [b'setsetting bricky 1\n', b'reset\n']
            transport.legacy.async_set_bricky.assert_not_awaited()
        finally:
            await ble.async_close()
    asyncio.run(run())


@pytest.mark.parametrize('options', [{'lifted': False}, {'firmware': b'1.1.76\0'}])
def test_bricky_rejects_on_base_and_unsupported_firmware(options):
    async def run():
        fake = BrickyBle(**options)
        ble = make_ble(fake)
        try:
            with pytest.raises(UnsupportedCapability):
                await ble.async_launch_bricky()
            assert not [p for c, p in fake.writes if c == B6]
        finally:
            await ble.async_close()
    asyncio.run(run())


@pytest.mark.parametrize('options,expected', [
    ({'fail_arm': True}, [b'setsetting bricky 1\n']),
    ({'rebase': True}, [b'setsetting bricky 1\n', b'setsetting bricky 0\n']),
    ({'reboot': False}, [b'setsetting bricky 1\n', b'reset\n']),
])
def test_bricky_uncertain_outcomes_never_replay_or_fall_back(monkeypatch, options, expected):
    monkeypatch.setattr(kettle_ble, 'BRICKY_SAVE_DELAY', 0.005)
    monkeypatch.setattr(kettle_ble, 'BRICKY_RESTART_TIMEOUT', 0.005)
    async def run():
        fake = BrickyBle(**options)
        ble = make_ble(fake)
        transport = KettleTransport('auto', 'http://192.0.2.1', ble)
        transport.http_backend = 'legacy_cli'
        transport.legacy.async_set_bricky = AsyncMock()
        try:
            with pytest.raises(CommandUncertain):
                await transport.async_launch_bricky()
            assert [p for c, p in fake.writes if c == B6] == expected
            assert ble.bricky_result['outcome'] == 'uncertain'
            transport.legacy.async_set_bricky.assert_not_awaited()
        finally:
            await ble.async_close()
    asyncio.run(run())


def test_bricky_wifi_only_never_uses_ble():
    async def run():
        ble = SimpleNamespace(async_launch_bricky=AsyncMock())
        transport = KettleTransport('wifi', 'http://192.0.2.1', ble)
        assert not transport.supports_ble_bricky
        with pytest.raises(UnsupportedCapability):
            await transport.async_launch_bricky()
        ble.async_launch_bricky.assert_not_awaited()
    asyncio.run(run())
