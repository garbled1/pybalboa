"""Tests module."""

from __future__ import annotations

import asyncio
import json
from datetime import time, timedelta
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from pybalboa import SpaClient
from pybalboa.control import EventMixin
from pybalboa.enums import (
    AccessibilityType,
    HeatMode,
    LowHighRange,
    MessageType,
    OffLowHighState,
    OffOnState,
    ReminderType,
    SettingsCode,
    TemperatureUnit,
    ToggleItemCode,
)
from pybalboa.exceptions import SpaMessageError
from pybalboa.utils import localnow

from .conftest import SpaServer, live_tasks

HOST = "localhost"


@pytest.mark.asyncio
async def test_bfbp20s(bfbp20s: SpaServer) -> None:
    """Test the spa client."""
    async with SpaClient(HOST, bfbp20s.port) as spa:
        assert spa.connected
        assert await spa.async_configuration_loaded()
        assert spa.configuration_loaded
        assert spa.model == "BFBP20S"
        assert spa.mac_address == "00:15:27:71:f1:9a"
        assert spa.software_version == "M100_220 V36.0"
        assert spa.pump_count == 1

        control = spa.pumps[0]
        assert control.name == "Pump 1"
        assert isinstance(control.state, OffLowHighState)
        assert control.state == OffLowHighState.OFF
        assert control.options == list(OffLowHighState)

        control = spa.lights[0]
        assert control.name == "Light 1"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.ON
        assert control.options == list(OffOnState)
        await control.set_state(OffOnState.OFF)
        assert bfbp20s.received_messages[-1]

        control = spa.lights[1]
        assert control.name == "Light 2"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.OFF
        assert control.options == list(OffOnState)

        assert spa.circulation_pump
        control = spa.circulation_pump
        assert control.name == "Circulation pump"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.ON
        assert control.options == list(OffOnState)

        control = spa.temperature_range
        assert control.name == "Temperature range"
        assert isinstance(control.state, LowHighRange)
        assert control.state == LowHighRange.HIGH
        assert control.options == list(LowHighRange)

        control = spa.heat_mode
        assert control.name == "Heat mode"
        assert isinstance(control.state, HeatMode)
        assert control.state == HeatMode.READY
        assert control.options == list(HeatMode)[:2]

        with patch("pybalboa.client.SpaClient.send_message") as send_message:
            await spa.configure_filter_cycle(
                1, start=time(1, 30), duration=timedelta(hours=3, minutes=15)
            )
            # validate a configure filter cycle message was awaited
            expected_message = [MessageType.FILTER_CYCLE, 1, 30, 3, 15, 135, 0, 1, 5]
            send_message.assert_any_await(*expected_message)
            # validate a request filter cycle message was awaited
            send_message.assert_any_await(
                MessageType.REQUEST, SettingsCode.FILTER_CYCLE, 0x00, 0x00
            )

            send_message.reset_mock()
            await spa.configure_filter_cycle(
                2,
                start=time(13, 15),
                duration=timedelta(hours=3, minutes=45),
                enabled=False,
            )
            # validate a configure filter cycle message was awaited
            expected_message = [MessageType.FILTER_CYCLE, 19, 0, 2, 0, 13, 15, 3, 45]
            send_message.assert_any_await(*expected_message)


@pytest.mark.asyncio
async def test_lpi501st(lpi501st: SpaServer) -> None:
    """Test the spa client."""
    async with SpaClient(HOST, lpi501st.port) as spa:
        assert spa.connected
        assert await spa.async_configuration_loaded()
        assert spa.configuration_loaded
        assert spa.model == "LPI501ST"
        assert spa.mac_address == "00:15:27:73:d1:47"
        assert spa.software_version == "M100_201 V36.0"
        assert spa.pump_count == 2

        control = spa.pumps[0]
        assert control.name == "Pump 1"
        assert isinstance(control.state, OffLowHighState)
        assert control.state == OffLowHighState.OFF
        assert control.options == list(OffLowHighState)

        control = spa.pumps[1]
        assert control.name == "Pump 2"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.OFF
        assert control.options == list(OffOnState)


@pytest.mark.asyncio
async def test_mxbp20(mxbp20: SpaServer) -> None:
    """Test the spa client."""
    async with SpaClient(HOST, mxbp20.port) as spa:
        assert spa.connected
        assert await spa.async_configuration_loaded()
        assert spa.configuration_loaded
        assert spa.model == "MXBP20"
        assert spa.pump_count == 2

        control = spa.pumps[0]
        assert control.name == "Pump 1"
        assert isinstance(control.state, OffLowHighState)
        assert control.state == OffLowHighState.OFF
        assert control.options == list(OffLowHighState)

        control = spa.pumps[1]
        assert control.name == "Pump 2"
        assert isinstance(control.state, OffLowHighState)
        assert control.state == OffLowHighState.OFF
        assert control.options == list(OffLowHighState)


@pytest.mark.asyncio
async def test_bp501g1(bp501g1: SpaServer) -> None:
    """Test the spa client."""
    async with SpaClient(HOST, bp501g1.port) as spa:
        assert spa.connected
        assert await spa.async_configuration_loaded()
        assert spa.configuration_loaded
        assert spa.model == "BP501G1"
        assert spa.mac_address == "00:15:27:73:5b:e2"
        assert spa.software_version == "M100_201 V20.0"
        assert spa.pump_count == 2

        assert len(spa.aux) == 0
        assert len(spa.blowers) == 0
        assert len(spa.lights) == 1
        assert len(spa.pumps) == 2

        assert spa.circulation_pump is None

        control = spa.pumps[0]
        assert control.name == "Pump 1"
        assert isinstance(control.state, OffLowHighState)
        assert control.state == OffLowHighState.LOW
        assert control.options == list(OffLowHighState)

        control = spa.pumps[1]
        assert control.name == "Pump 2"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.ON
        assert control.options == list(OffOnState)

        control = spa.lights[0]
        assert control.name == "Light 1"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.OFF
        assert control.options == list(OffOnState)
        await control.set_state(OffOnState.ON)
        assert bp501g1.received_messages[-1]

        control = spa.temperature_range
        assert control.name == "Temperature range"
        assert isinstance(control.state, LowHighRange)
        assert control.state == LowHighRange.HIGH
        assert control.options == list(LowHighRange)

        control = spa.heat_mode
        assert control.name == "Heat mode"
        assert isinstance(control.state, HeatMode)
        assert control.state == HeatMode.READY
        assert control.options == list(HeatMode)[:2]


@pytest.mark.asyncio
async def test_bp6013g1(bp6013g1: SpaServer) -> None:
    """Test the spa client."""
    async with SpaClient(HOST, bp6013g1.port) as spa:
        assert spa.connected
        assert await spa.async_configuration_loaded()
        assert spa.configuration_loaded
        assert spa.model == "BP6013G1"
        assert spa.mac_address == "00:15:27:e4:00:9d"
        assert spa.software_version == "M100_226 V43.0"
        assert spa.pump_count == 1

        assert len(spa.aux) == 0
        assert len(spa.blowers) == 1
        assert len(spa.lights) == 1
        assert len(spa.pumps) == 1

        assert spa.temperature_unit == TemperatureUnit.CELSIUS

        assert spa.circulation_pump

        control = spa.pumps[0]
        assert control.name == "Pump 1"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.OFF
        assert control.options == list(OffOnState)

        control = spa.lights[0]
        assert control.name == "Light 1"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.ON
        assert control.options == list(OffOnState)
        await control.set_state(OffOnState.OFF)
        assert bp6013g1.received_messages[-1]

        control = spa.blowers[0]
        assert control.name == "Blower 1"
        assert isinstance(control.state, OffOnState)
        assert control.state == OffOnState.OFF
        assert control.options == list(OffOnState)
        await control.set_state(OffOnState.ON)
        assert bp6013g1.received_messages[-1]

        control = spa.temperature_range
        assert control.name == "Temperature range"
        assert isinstance(control.state, LowHighRange)
        assert control.state == LowHighRange.HIGH
        assert control.options == list(LowHighRange)

        control = spa.heat_mode
        assert control.name == "Heat mode"
        assert isinstance(control.state, HeatMode)
        assert control.state == HeatMode.READY
        assert control.options == list(HeatMode)[:2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "error_message", "method", "params"),
    [
        (
            ValueError,
            "Invalid filter cycle",
            "configure_filter_cycle",
            {"filter_cycle": None},
        ),
        (
            ValueError,
            "Invalid filter cycle",
            "configure_filter_cycle",
            {"filter_cycle": 3},
        ),
        (ValueError, "At least one of", "configure_filter_cycle", {"filter_cycle": 1}),
        (
            ValueError,
            "Only one of",
            "configure_filter_cycle",
            {"filter_cycle": 1, "end": time(), "duration": timedelta(hours=1)},
        ),
        (
            ValueError,
            "Filter cycle 1 cannot be disabled",
            "configure_filter_cycle",
            {"filter_cycle": 1, "start": time(), "enabled": False},
        ),
        (
            ValueError,
            "Filter cycle 1 requires",
            "configure_filter_cycle",
            {"filter_cycle": 1, "enabled": True},
        ),
        (
            ValueError,
            "Invalid duration",
            "configure_filter_cycle",
            {"filter_cycle": 1, "duration": timedelta()},
        ),
        (
            ValueError,
            "Invalid duration",
            "configure_filter_cycle",
            {"filter_cycle": 1, "duration": timedelta(minutes=5)},
        ),
        (ValueError, "Invalid fault log entry", "request_fault_log", {"entry": -1}),
        (ValueError, "Invalid fault log entry", "request_fault_log", {"entry": 25}),
        (ValueError, "Invalid temperature", "set_temperature", {"temperature": 0}),
        (ValueError, "Invalid time", "set_time", {"hour": 45, "minute": 0}),
    ],
)
async def test_client_errors(
    bfbp20s: SpaServer,
    error: Exception,
    error_message: str,
    method: str,
    params: dict | None,
) -> None:
    """Test the spa client."""
    async with SpaClient(HOST, bfbp20s.port) as spa:
        with pytest.raises(error, match=error_message):
            await getattr(spa, method)(**(params or {}))


@pytest.mark.asyncio
async def test_require_first_frame_rejects_zombie(
    bfbp20s_silent: SpaServer,
) -> None:
    """A TCP handshake that never produces a spa frame is treated as failure."""
    spa = SpaClient(
        HOST,
        bfbp20s_silent.port,
        require_first_frame=True,
        first_frame_timeout=1,
    )
    try:
        assert await spa.connect() is False
        assert spa.connected is False
    finally:
        await spa.disconnect()


@pytest.mark.asyncio
async def test_require_first_frame_accepts_normal_spa(bfbp20s: SpaServer) -> None:
    """A responsive spa still connects successfully with the guard enabled."""
    async with SpaClient(
        HOST,
        bfbp20s.port,
        require_first_frame=True,
        first_frame_timeout=5,
    ) as spa:
        assert spa.connected
        assert await spa.async_configuration_loaded()
        assert spa.model == "BFBP20S"


@pytest.mark.asyncio
async def test_stale_teardown_closes_zombie_socket(
    bfbp20s_silent_after: SpaServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Listener tears down the writer after ``max_stale_windows`` of silence."""
    spa = SpaClient(
        HOST,
        bfbp20s_silent_after.port,
        stale_after=1,
        max_stale_windows=2,
    )
    try:
        assert await spa.connect()
        # Server stops responding ~1s after connect; after 2 silent windows
        # of 1s each, the listener should close the writer. The connection
        # monitor will reconnect quickly on localhost so we watch the log
        # for the tear-down warning rather than a transient `connected` flip.
        with caplog.at_level("WARNING", logger="pybalboa.client"):
            for _ in range(60):  # ~6s ceiling — enough for 1s + 2×1s + margin
                await asyncio.sleep(0.1)
                if any(
                    "tearing down zombie socket" in r.message for r in caplog.records
                ):
                    break
            else:  # pragma: no cover — only fires if tear-down never happened
                pytest.fail("stale_after tear-down never fired")
    finally:
        await spa.disconnect()


@pytest.mark.asyncio
async def test_default_kwargs_preserve_legacy_behavior(bfbp20s: SpaServer) -> None:
    """Constructing SpaClient without new kwargs."""
    spa = SpaClient(HOST, bfbp20s.port)
    assert spa._stale_after is None
    assert spa._require_first_frame is False
    # Backoff defaults reproduce the historical `min(1 * 2**attempt + jitter, 60)`.
    assert spa._backoff_initial == 1.0
    assert spa._backoff_factor == 2.0
    assert spa._backoff_max == 60.0


@pytest.mark.asyncio
async def test_reconnect_keeps_single_monitor_and_listener(
    bfbp20s_silent_after: SpaServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reconnects started by the monitor don't pile up monitors or listeners."""
    spa = SpaClient(
        HOST, bfbp20s_silent_after.port, stale_after=0.5, max_stale_windows=2
    )
    try:
        assert await spa.connect()
        with caplog.at_level("WARNING", logger="pybalboa.client"):
            for _ in range(70):
                await asyncio.sleep(0.1)
                teardowns = sum(
                    "tearing down zombie socket" in r.message for r in caplog.records
                )
                if teardowns >= 1 and spa.connected:
                    break
            else:  # pragma: no cover
                pytest.fail("expected a tear-down followed by a reconnect")
        assert len(live_tasks("_monitor")) == 1
        assert len(live_tasks("_start_listener")) == 1
    finally:
        await spa.disconnect()
    assert not live_tasks("_monitor")
    assert not live_tasks("_start_listener")


@pytest.mark.asyncio
async def test_monitor_backoff_resets_after_reconnect() -> None:
    """A successful reconnect starts the backoff over for the next outage."""
    spa = SpaClient(HOST)
    results = iter([False, False, True, False])
    delays: list[float] = []

    async def fake_connect() -> bool:
        return next(results)

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 3:
            spa._disconnect = True

    with (
        patch.object(spa, "_connect", side_effect=fake_connect),
        patch("pybalboa.client.asyncio.sleep", side_effect=fake_sleep),
        patch("pybalboa.client.uniform", return_value=0),
    ):
        await spa._monitor()
    assert delays == [1, 2, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (0x00, AccessibilityType.ALL),
        (0x10, AccessibilityType.PUMP_LIGHT),
        (0x20, AccessibilityType.NONE),
        (0x30, AccessibilityType.NONE),
        # temperature unit, 24-hour clock and filter cycle bits don't count
        (0x0F, AccessibilityType.ALL),
        (0x1F, AccessibilityType.PUMP_LIGHT),
        (0x2F, AccessibilityType.NONE),
    ],
)
async def test_accessibility_type(flags: int, expected: AccessibilityType) -> None:
    """Test the panel lock (accessibility type) is decoded from status byte 9."""
    fixture = Path(__file__).parent / "fixtures" / "bfbp20s.json"
    status = bytearray(
        bytes.fromhex(json.loads(fixture.read_text())["status_update"])[4:-1]
    )
    status[9] = flags
    spa = SpaClient(HOST)
    spa._parse_status_update(bytes(status))
    assert spa._accessibility_type == expected


@pytest.mark.asyncio
async def test_monitor_backoff_does_not_overflow() -> None:
    """A long outage keeps retrying at the maximum delay instead of overflowing."""
    spa = SpaClient(HOST, backoff_max=60)
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == 2000:  # past 2.0**1024, which overflows a float
            spa._disconnect = True

    with (
        patch.object(spa, "_connect", return_value=False),
        patch("pybalboa.client.asyncio.sleep", side_effect=fake_sleep),
        patch("pybalboa.client.uniform", return_value=0),
    ):
        await spa._monitor()
    assert delays[:7] == [1, 2, 4, 8, 16, 32, 60]
    assert delays[-1] == 60


@pytest.mark.asyncio
async def test_first_frame_timeout_keeps_fractions(bfbp20s_silent: SpaServer) -> None:
    """A fractional first_frame_timeout is used as given, not truncated to 0."""
    spa = SpaClient(
        HOST, bfbp20s_silent.port, require_first_frame=True, first_frame_timeout=0.5
    )
    try:
        with patch(
            "pybalboa.client.read_one_message", side_effect=TimeoutError
        ) as read:
            assert await spa.connect() is False
        assert read.call_args.args[1] == pytest.approx(0.5, abs=0.05)
    finally:
        await spa.disconnect()


@pytest.mark.asyncio
async def test_cancelled_first_frame_closes_connection(
    bfbp20s_silent: SpaServer,
) -> None:
    """Cancelling connect() during the first-frame check closes the connection."""
    spa = SpaClient(
        HOST, bfbp20s_silent.port, require_first_frame=True, first_frame_timeout=5
    )
    try:
        task = asyncio.ensure_future(spa.connect())
        for _ in range(50):
            await asyncio.sleep(0.01)
            if spa._writer is not None:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert spa._writer is None
        assert not spa.connected
        assert spa._listener is None
        assert spa._connection_monitor is None
    finally:
        await spa.disconnect()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"stale_after": 0},
        {"max_stale_windows": 1},
        {"first_frame_timeout": 0},
        {"backoff_initial": 0},
        {"backoff_max": 0},
        {"backoff_factor": 0.5},
    ],
)
def test_invalid_resilience_options(kwargs: dict[str, float]) -> None:
    """Out-of-range resilience options are rejected."""
    with pytest.raises(ValueError):
        SpaClient(HOST, **kwargs)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_first_frame_skips_malformed_frames() -> None:
    """A malformed first frame is skipped instead of failing the connection."""
    spa = SpaClient(HOST, require_first_frame=True, first_frame_timeout=1)
    spa._reader = asyncio.StreamReader()
    frame = b"frame"
    with (
        patch(
            "pybalboa.client.read_one_message",
            side_effect=[SpaMessageError("bad"), SpaMessageError("bad"), frame],
        ),
        patch.object(spa, "_process_message") as process,
    ):
        assert await spa._await_first_frame() is True
    process.assert_called_once_with(frame)


@pytest.mark.asyncio
async def test_first_frame_fails_after_only_malformed_frames() -> None:
    """Only malformed frames until the timeout still fails the connection."""
    spa = SpaClient(HOST, require_first_frame=True, first_frame_timeout=0.2)
    spa._reader = asyncio.StreamReader()

    async def bad_frame(*_: object) -> bytes:
        await asyncio.sleep(0.01)
        raise SpaMessageError("bad")

    with patch("pybalboa.client.read_one_message", side_effect=bad_frame):
        assert await spa._await_first_frame() is False


@pytest.mark.asyncio
async def test_listener_pings_and_resets_silent_windows() -> None:
    """Every counted silent window is pinged, and received bytes reset the count."""
    spa = SpaClient(HOST, stale_after=1, max_stale_windows=2)
    spa._reader = asyncio.StreamReader()
    spa._writer = MagicMock()
    spa._last_message_sent = localnow()  # recent: the ping would normally be skipped
    reads = [TimeoutError, SpaMessageError("bad"), TimeoutError, TimeoutError]
    with (
        patch.object(
            SpaClient, "connected", new_callable=PropertyMock, return_value=True
        ),
        patch("pybalboa.client.read_one_message", side_effect=reads) as read,
        patch.object(spa, "send_device_present") as ping,
        patch.object(spa, "_close_writer") as close,
    ):
        await spa._start_listener()
    assert read.call_count == 4  # the malformed frame restarted the count
    assert ping.call_count == 3
    close.assert_awaited_once()


@pytest.mark.asyncio
async def test_first_frame_error_closes_connection(bfbp20s_silent: SpaServer) -> None:
    """An unexpected error during the first-frame check closes the connection."""
    spa = SpaClient(HOST, bfbp20s_silent.port, require_first_frame=True)
    try:
        with (
            patch.object(spa, "_await_first_frame", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            await spa.connect()
        assert spa._writer is None
        assert not spa.connected
    finally:
        await spa.disconnect()


@pytest.mark.asyncio
async def test_monitor_survives_connect_error() -> None:
    """An unexpected error while reconnecting is retried, not fatal to the monitor."""
    spa = SpaClient(HOST)
    calls = 0

    async def fake_connect() -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        spa._disconnect = True
        return False

    with (
        patch.object(spa, "_connect", side_effect=fake_connect),
        patch("pybalboa.client.asyncio.sleep"),
    ):
        await spa._monitor()
    assert calls == 2


@pytest.mark.asyncio
async def test_clear_notifications() -> None:
    """Clearing notifications sends the clear notification toggle."""
    spa = SpaClient(HOST)
    with patch.object(spa, "send_message") as send_message:
        await spa.clear_notifications()
    send_message.assert_awaited_once_with(
        MessageType.TOGGLE_STATE, ToggleItemCode.CLEAR_NOTIFICATION
    )


def test_emit_isolates_listener_errors(caplog: pytest.LogCaptureFixture) -> None:
    """A failing listener is logged and does not stop the remaining listeners."""
    events = EventMixin()
    calls: list[str] = []

    def bad() -> None:
        calls.append("bad")
        raise RuntimeError("boom")

    events.on("update", bad)
    events.on("update", lambda: calls.append("good"))

    with caplog.at_level("ERROR", logger="pybalboa.control"):
        events.emit("update")

    assert calls == ["bad", "good"]
    assert any(r.exc_info and "update listener" in r.message for r in caplog.records)


def test_emit_allows_unsubscribe_during_emit() -> None:
    """A listener that unsubscribes itself does not cause the next one to be skipped."""
    events = EventMixin()
    calls: list[str] = []

    def once() -> None:
        calls.append("once")
        unsubscribe()

    unsubscribe = events.on("update", once)
    events.on("update", lambda: calls.append("next"))

    events.emit("update")
    events.emit("update")

    assert calls == ["once", "next", "next"]


@pytest.mark.parametrize(
    ("name", "reminder"),
    [
        ("bfbp20s", ReminderType.CLEAN_FILTER),
        # a reminder code that is not documented anywhere yet
        ("bp6013g1", ReminderType.UNKNOWN),
        ("bp501g1", ReminderType.NONE),
        ("lpi501st", ReminderType.NONE),
        ("mxbp20", ReminderType.NONE),
    ],
)
def test_reminder_from_fixtures(name: str, reminder: ReminderType) -> None:
    """Reminders are decoded from status bytes 1 and 6."""
    fixture = Path(__file__).parent / "fixtures" / f"{name}.json"
    spa = SpaClient(HOST)
    spa._parse_status_update(
        bytes.fromhex(json.loads(fixture.read_text())["status_update"])[4:-1]
    )
    assert spa.reminder == reminder


@pytest.mark.parametrize(
    ("mode", "reminder_type", "reminder"),
    [
        (0x00, 0x04, ReminderType.NONE),  # byte 6 ignored without a reminder
        # rest mode with an unknown temperature, as seen on a real BFBP20S
        (0x01, 0x26, ReminderType.NONE),
        (0x03, 0x09, ReminderType.CHECK_SANITIZER),
        (0x03, 0x0A, ReminderType.CHECK_PH),
    ],
)
def test_reminder_requires_reminder_mode(
    mode: int, reminder_type: int, reminder: ReminderType
) -> None:
    """Byte 6 is only read as a reminder when byte 1 says one is showing."""
    fixture = Path(__file__).parent / "fixtures" / "bfbp20s.json"
    status = bytearray(
        bytes.fromhex(json.loads(fixture.read_text())["status_update"])[4:-1]
    )
    status[1] = mode
    status[6] = reminder_type
    spa = SpaClient(HOST)
    spa._parse_status_update(bytes(status))
    assert spa.reminder == reminder


def test_emit_skips_listener_unsubscribed_during_emit() -> None:
    """A listener unsubscribed by an earlier one is not called in the same emit."""
    events = EventMixin()
    calls: list[str] = []

    def first() -> None:
        calls.append("first")
        unsubscribe_second()

    events.on("update", first)
    unsubscribe_second = events.on("update", lambda: calls.append("second"))

    events.emit("update")

    assert calls == ["first"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unit", "temperature", "expected"),
    [
        # 36.5 °C converted to Fahrenheit is 97.7 °F
        (TemperatureUnit.FAHRENHEIT, 36.5 * 1.8 + 32, 98),
        (TemperatureUnit.FAHRENHEIT, 101.0, 101),
        # 100 °F converted to Celsius is 37.78 °C, sent in half degrees
        (TemperatureUnit.CELSIUS, (100 - 32) / 1.8, 76),
        (TemperatureUnit.CELSIUS, 37.5, 75),
    ],
)
async def test_set_temperature_rounds_to_nearest_step(
    unit: TemperatureUnit, temperature: float, expected: int
) -> None:
    """A converted temperature is sent as the nearest step the spa accepts."""
    spa = SpaClient(HOST)
    spa._temperature_unit = unit
    spa._temperature_range = 1
    with patch.object(spa, "send_message") as send_message:
        await spa.set_temperature(temperature)
    send_message.assert_awaited_once_with(MessageType.SET_TEMPERATURE, expected)
