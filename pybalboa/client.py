"""Balboa spa client."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, time, timedelta
from random import uniform
from typing import Any, Self, TypeVar, cast

from .chromazone import Chromazone
from .control import EVENT_UPDATE, EventMixin, FaultLog, HeatModeSpaControl, SpaControl
from .discovery import async_discover
from .enums import (
    AccessibilityType,
    ControlType,
    HeatState,
    LowHighRange,
    MessageType,
    ReminderType,
    SettingsCode,
    SpaState,
    TemperatureUnit,
    ToggleItemCode,
    WiFiState,
)
from .exceptions import (
    SpaConfigurationNotLoadedError,
    SpaConnectionError,
    SpaMessageError,
)
from .utils import (
    DEFAULT_READ_TIMEOUT,
    byte_parser,
    calculate_checksum,
    calculate_time,
    calculate_time_difference,
    cancel_task,
    default,
    localnow,
    read_one_message,
    to_celsius,
)

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")

DEFAULT_PORT = 4257
MESSAGE_DELIMETER_BYTE = b"~"
MESSAGE_DELIMETER = MESSAGE_DELIMETER_BYTE[0]
MESSAGE_SEND = [0x0A, 0xBF]

# Chromazone configuration/palette requests: on every connection, first on the
# first 0x32 status, then again for any part not received on this connection
# every CHROMAZONE_REQUEST_INTERVAL status messages (about one a second), at most
# CHROMAZONE_REQUEST_ATTEMPTS times per connection
CHROMAZONE_REQUEST_INTERVAL = 5
CHROMAZONE_REQUEST_ATTEMPTS = 3

ACCESSIBILITY_TYPE_MAP = {
    16: AccessibilityType.PUMP_LIGHT,
    32: AccessibilityType.NONE,
    48: AccessibilityType.NONE,
}


class SpaClient(EventMixin):
    """Spa client."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        mac_address: str | None = None,
        stale_after: float | None = None,
        max_stale_windows: int = 3,
        require_first_frame: bool = False,
        first_frame_timeout: float | None = None,
        backoff_initial: float = 1.0,
        backoff_factor: float = 2.0,
        backoff_max: float = 60.0,
    ) -> None:
        """Initialize a spa client.

        Resilience options (all opt-in):

        stale_after:
            If set, length in seconds of one silence window used to detect a
            zombie socket. After ``max_stale_windows`` consecutive windows with
            no data received (despite send_device_present pings), the writer is
            closed so the connection monitor can reconnect. ``None`` disables
            this tear-down entirely.
        max_stale_windows:
            Number of consecutive silent windows tolerated before tear-down.
            At least 2, so the first ping has a full window to be answered.
            Only meaningful when ``stale_after`` is set.
        require_first_frame:
            If True, ``connect()`` waits for the first spa frame to arrive
            before declaring success. Modules that accept the TCP handshake
            but never send data are rejected instead of treated as connected.
        first_frame_timeout:
            Seconds to wait for the first frame when ``require_first_frame`` is
            True. Defaults to 15.
        backoff_initial, backoff_factor, backoff_max:
            Reconnect backoff parameters used by the internal monitor after
            a failed reconnect attempt.

        Raises ``ValueError`` if a resilience option is out of range.
        """
        if stale_after is not None and stale_after <= 0:
            raise ValueError("stale_after must be greater than 0")
        if max_stale_windows < 2:
            raise ValueError("max_stale_windows must be at least 2")
        if first_frame_timeout is not None and first_frame_timeout <= 0:
            raise ValueError("first_frame_timeout must be greater than 0")
        if backoff_initial <= 0 or backoff_max <= 0:
            raise ValueError("backoff_initial and backoff_max must be greater than 0")
        if backoff_factor < 1:
            raise ValueError("backoff_factor must be at least 1")
        super().__init__()
        self._host = host
        self._port = port

        self._stale_after = stale_after
        self._max_stale_windows = max_stale_windows
        self._require_first_frame = require_first_frame
        self._first_frame_timeout = first_frame_timeout
        self._backoff_initial = backoff_initial
        self._backoff_factor = backoff_factor
        self._backoff_max = backoff_max

        self._device_configuration_loaded = False
        self._filter_cycle_loaded = False
        self._module_identification_loaded = False
        self._setup_parameters_loaded = False
        self._system_information_loaded = False
        self._configuration_loaded: asyncio.Event = asyncio.Event()

        self._last_log_mesage: bytes | None = None
        self._previous_status: bytes | None = None
        self._last_message_received: datetime | None = None
        self._last_message_sent: datetime | None = None

        self._disconnect = False
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._connection_monitor: asyncio.Task | None = None
        self._listener: asyncio.Task | None = None
        self._configuration_task: asyncio.Task | None = None

        self._controls: list[SpaControl] = [
            HeatModeSpaControl(self),
            SpaControl(self, ControlType.TEMPERATURE_RANGE, list(LowHighRange)),
        ]

        # module identification
        self._idigi_device_id: str | None = None
        self._mac_address: str | None = mac_address

        # system information
        self._dip_switch: str | None = None
        self._configuration_signature: str | None = None
        self._current_setup: int | None = None
        self._heater_type: str | None = None
        self._model: str | None = None
        self._software_version: str | None = None
        self._voltage: int | None = None

        # setup parameters
        self._low_range: tuple[tuple[int, int], tuple[float, float]] = (
            (50, 99),
            (10.0, 37.0),
        )
        self._high_range: tuple[tuple[int, int], tuple[float, float]] = (
            (80, 104),
            (26.5, 40.0),
        )
        self._pump_count: int = 0

        # filter cycle
        self._filter_cycle_1_start: time | None = None
        self._filter_cycle_1_duration: timedelta = timedelta()
        self._filter_cycle_1_end: time | None = None
        self._filter_cycle_2_enabled: bool = False
        self._filter_cycle_2_start: time | None = None
        self._filter_cycle_2_duration: timedelta = timedelta()
        self._filter_cycle_2_end: time | None = None

        # status update
        self._accessibility_type: AccessibilityType = AccessibilityType.NONE
        self._chromazone: Chromazone | None = None
        self._chromazone_status_count = 0
        self._chromazone_request_attempts = 0
        self._chromazone_received: set[MessageType] = set()
        self._filter_cycle_1_running: bool = False
        self._filter_cycle_2_running: bool = False
        self._heat_state: HeatState = HeatState.OFF
        self._is_24_hour: bool = False
        self._reminder: ReminderType = ReminderType.NONE
        self._state: SpaState = SpaState.UNKNOWN
        self._time_hour: int = 0
        self._time_minute: int = 0
        self._time_offset: timedelta = timedelta(0)
        self._temperature_unit: TemperatureUnit = TemperatureUnit.FAHRENHEIT
        self._temperature: float | None = None
        self._target_temperature: float | None = None
        self._temperature_range: int = 0
        self._wifi_state: WiFiState | None = None

        # fault log
        self._fault: FaultLog | None = None

    def _require_configured(self, value: _T | None) -> _T:
        """Ensure the given value is set before returning it, otherwise raise an error."""
        if value is None:
            raise SpaConfigurationNotLoadedError
        return value

    @property
    def host(self) -> str:
        """Return the host address."""
        return self._host

    @property
    def available(self) -> bool:
        """Return True if the client is connected and available."""
        if self.connected and self.last_message_received is not None:
            return self.last_message_received >= localnow() - timedelta(seconds=15)
        return False

    @property
    def connected(self) -> bool:
        """Return `True` if the client is connected."""
        if self._writer is None:
            return False
        return self._writer.transport.is_reading()  # type: ignore

    @property
    def last_message_received(self) -> datetime | None:
        """Return the last message received datetime."""
        return self._last_message_received

    @property
    def configuration_signature(self) -> str | None:
        """Return the configuration signature."""
        return self._configuration_signature

    @property
    def controls(self) -> list[SpaControl]:
        """Return the controls available."""
        return self._controls

    @property
    def current_setup(self) -> int | None:
        """Return the current setup."""
        return self._current_setup

    @property
    def dip_switch(self) -> str | None:
        """Return the dip switch settings."""
        return self._dip_switch

    @property
    def fault(self) -> FaultLog | None:
        """Return the last received fault."""
        return self._fault

    @property
    def filter_cycle_1_start(self) -> time | None:
        """Return filter cycle 1 start time."""
        return self._filter_cycle_1_start

    @property
    def filter_cycle_1_duration(self) -> timedelta:
        """Return filter cycle 1 duration."""
        return self._filter_cycle_1_duration

    @property
    def filter_cycle_1_end(self) -> time | None:
        """Return filter cycle 1 end time."""
        return self._filter_cycle_1_end

    @property
    def filter_cycle_1_running(self) -> bool:
        """Return `True` if filter cycle 1 is running."""
        return self._filter_cycle_1_running

    @property
    def filter_cycle_2_enabled(self) -> bool:
        """Return `True` if filter cycle 2 is enabled."""
        return self._filter_cycle_2_enabled

    @property
    def filter_cycle_2_start(self) -> time | None:
        """Return filter cycle 2 start time."""
        return self._filter_cycle_2_start

    @property
    def filter_cycle_2_duration(self) -> timedelta:
        """Return filter cycle 2 duration."""
        return self._filter_cycle_2_duration

    @property
    def filter_cycle_2_end(self) -> time | None:
        """Return filter cycle 2 end time."""
        return self._filter_cycle_2_end

    @property
    def filter_cycle_2_running(self) -> bool:
        """Return `True` if filter cycle 2 is running."""
        return self._filter_cycle_2_running

    @property
    def heat_state(self) -> HeatState:
        """Return the heat state."""
        return self._heat_state

    @property
    def heater_type(self) -> str | None:
        """Return the heater type."""
        return self._heater_type

    @property
    def idigi_device_id(self) -> str | None:
        """Return the iDigi Device Id."""
        return self._idigi_device_id

    @property
    def mac_address(self) -> str:
        """Return the MAC address."""
        return self._require_configured(self._mac_address)

    @property
    def model(self) -> str:
        """Return the model."""
        return self._require_configured(self._model)

    @property
    def pump_count(self) -> int:
        """Return the number of pumps."""
        return self._pump_count

    @property
    def reminder(self) -> ReminderType:
        """Return the reminder shown on the spa panel, if any."""
        return self._reminder

    @property
    def software_version(self) -> str | None:
        """Return the software version."""
        return self._software_version

    @property
    def state(self) -> SpaState:
        """Return the spa state."""
        return self._state

    @property
    def temperature_unit(self) -> TemperatureUnit:
        """Return the temperatre unit."""
        return self._temperature_unit

    @property
    def temperature(self) -> float | None:
        """Return the temperature."""
        return self._temperature

    @property
    def target_temperature(self) -> float:
        """Return the target temperature."""
        return self._require_configured(self._target_temperature)

    @property
    def temperature_minimum(self) -> float:
        """Return the temperature minimum."""
        valid_temps = (self._low_range, self._high_range)[self._temperature_range]
        return valid_temps[self._temperature_unit][0]

    @property
    def temperature_maximum(self) -> float:
        """Return the temperature maximum."""
        valid_temps = (self._low_range, self._high_range)[self._temperature_range]
        return valid_temps[self._temperature_unit][1]

    @property
    def time_hour(self) -> int:
        """Return the hour."""
        return self._time_hour

    @property
    def time_minute(self) -> int:
        """Return the minute."""
        return self._time_minute

    @property
    def is_24_hour(self) -> bool:
        """Return `True` if 24-hour time.."""
        return self._is_24_hour

    @property
    def voltage(self) -> int | None:
        """Return the voltage."""
        return self._voltage

    @property
    def aux(self) -> list[SpaControl]:
        """Return the aux controls."""
        return self.get_controls(ControlType.AUX)

    @property
    def blowers(self) -> list[SpaControl]:
        """Return the blower controls."""
        return self.get_controls(ControlType.BLOWER)

    @property
    def circulation_pump(self) -> SpaControl | None:
        """Return the circulation pump control."""
        return next(iter(self.get_controls(ControlType.CIRCULATION_PUMP)), None)

    @property
    def heat_mode(self) -> SpaControl:
        """Return the heat mode control."""
        return self.get_controls(ControlType.HEAT_MODE)[0]

    @property
    def lights(self) -> list[SpaControl]:
        """Return the light controls."""
        return self.get_controls(ControlType.LIGHT)

    @property
    def misters(self) -> list[SpaControl]:
        """Return the mister controls."""
        return self.get_controls(ControlType.MISTER)

    @property
    def pumps(self) -> list[SpaControl]:
        """Return the pump controls."""
        return self.get_controls(ControlType.PUMP)

    @property
    def temperature_range(self) -> SpaControl:
        """Return the temperature range controls."""
        return self.get_controls(ControlType.TEMPERATURE_RANGE)[0]

    def get_controls(self, control_type: ControlType) -> list[SpaControl]:
        """Get controls based on control type."""
        return [
            control for control in self.controls if control.control_type == control_type
        ]

    @property
    def chromazone(self) -> Chromazone | None:
        """Return the Chromazone lighting, or None if the spa hasn't reported any."""
        return self._chromazone

    @property
    def configuration_loaded(self) -> bool:
        """Return `True` if the configuration is loaded."""
        return self._configuration_loaded.is_set()

    def get_current_time(self) -> datetime:
        """Return the current timezone-aware spa datetime."""
        return localnow() + self._time_offset

    async def async_configuration_loaded(self, timeout: float = 15) -> bool:
        """Wait for configuration to complete."""
        if self.configuration_loaded:
            return True
        try:
            return await asyncio.wait_for(self._configuration_loaded.wait(), timeout)
        except TimeoutError:
            return False

    def _check_configuration_loaded(self) -> None:
        """Return `True` if the spa is fully configured."""
        if all(
            (
                self._device_configuration_loaded,
                self._filter_cycle_loaded,
                self._module_identification_loaded,
                self._setup_parameters_loaded,
                self._system_information_loaded,
                self._previous_status,
            )
        ):
            assert self._previous_status
            self._parse_status_update(self._previous_status, True)
            self._configuration_loaded.set()

    async def connect(self) -> bool:
        """Connect to the spa."""
        self._disconnect = False
        return await self._connect()

    async def _connect(self) -> bool:
        """Connect to the spa."""
        if self.connected:
            _LOGGER.debug("%s -- already connected", self._host)
            return True
        if self._disconnect:
            _LOGGER.debug(
                "%s -- connect skipped due to previous disconnect request", self._host
            )
            return False

        # Stop the previous listener and configuration requests, and close any
        # connection left behind, so they can't use the new connection and the
        # old writer isn't leaked.
        await cancel_task(self._listener)
        await cancel_task(self._configuration_task)
        await self._close_writer()

        _LOGGER.debug("%s -- establishing connection", self._host)
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port), 10
            )
        except (ConnectionRefusedError, TimeoutError, OSError) as err:
            msg = "Timed out" if isinstance(err, TimeoutError) else err
            _LOGGER.error("%s ## cannot connect: %s", self._host, msg)
        except Exception as ex:  # pylint: disable=broad-except # noqa: BLE001
            _LOGGER.error("%s ## error connecting: %s", self._host, ex)
        else:
            _LOGGER.debug("%s -- connected", self._host)
            # before the first frame, which may already be a Chromazone status
            self._chromazone_status_count = 0
            self._chromazone_request_attempts = 0
            self._chromazone_received = set()  # ask again: may have changed
            if self._require_first_frame:
                try:
                    if not await self._await_first_frame():
                        return False
                except BaseException:
                    # cancelled or failed: don't leave a half-validated
                    # connection that looks connected
                    await self._close_writer()
                    raise
            self._listener = asyncio.ensure_future(self._start_listener())
            self._configuration_task = asyncio.ensure_future(
                self.request_all_configuration(True)
            )
            # Reconnects are started by the monitor itself, so keep a running
            # monitor rather than replacing it; one is started only if none is.
            if self._connection_monitor is None or self._connection_monitor.done():
                self._connection_monitor = asyncio.ensure_future(self._monitor())
        return self.connected

    async def _monitor(self) -> None:
        """Reconnect whenever the connection drops, until disconnected."""
        attempt = 0
        while not self._disconnect:
            while self.connected:
                await asyncio.sleep(1)
            try:
                connected = await self._connect()
            except Exception:  # pylint: disable=broad-except
                # an unexpected error must not end reconnecting for good
                _LOGGER.exception("%s ## unexpected error reconnecting", self._host)
                connected = False
            if connected:
                attempt = 0  # start backoff over for the next outage
                continue
            exponential = self._backoff_initial * self._backoff_factor**attempt
            await asyncio.sleep(min(exponential + uniform(0, 1), self._backoff_max))
            # stop growing once the delay is capped, so the power can't overflow
            if exponential < self._backoff_max:
                attempt += 1

    async def _await_first_frame(self) -> bool:
        """Read one valid frame before declaring the connection healthy.

        Malformed frames are skipped until the timeout. Returns True on success
        (frame processed inline; caller continues normal startup). Returns False
        for a "zombie" TCP handshake — the socket is torn down so the caller can
        back off and retry.
        """
        assert self._reader is not None
        timeout = (
            self._first_frame_timeout
            if self._first_frame_timeout is not None
            else DEFAULT_READ_TIMEOUT
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                if (remaining := deadline - loop.time()) <= 0:
                    raise TimeoutError
                data = await asyncio.wait_for(
                    read_one_message(self._reader, remaining), remaining
                )
            except SpaMessageError as err:
                _LOGGER.debug("%s ## %s", self._host, err)
                continue
            except (TimeoutError, asyncio.IncompleteReadError, OSError) as err:
                _LOGGER.error(
                    "%s ## no frame received within %ss (zombie socket): %s",
                    self._host,
                    timeout,
                    err,
                )
                await self._close_writer()
                return False
            break
        _LOGGER.debug("%s -- first frame received", self._host)
        self._process_message(data)
        return True

    async def _close_writer(self) -> None:
        """Close the current connection, if any, and clear the reader and writer."""
        writer = self._writer
        self._reader = self._writer = None
        if writer is None:
            return
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "%s -- ignored error closing connection", self._host, exc_info=True
            )

    async def disconnect(self) -> None:
        """Disconnect from the spa."""
        _LOGGER.debug("%s -- disconnect requested", self._host)
        self._disconnect = True
        await cancel_task(self._connection_monitor)
        await self._close_writer()
        await cancel_task(self._listener)
        await cancel_task(self._configuration_task)
        _LOGGER.debug("%s -- disconnected", self._host)

    async def _start_listener(self) -> None:
        """Start the listener."""
        timeout = (
            self._stale_after if self._stale_after is not None else DEFAULT_READ_TIMEOUT
        )
        tear_down_enabled = self._stale_after is not None
        wait_time = timedelta(seconds=timeout)
        silent_windows = 0
        # Use this connection's reader and writer throughout, so a listener
        # that outlives its connection can't touch a newer one.
        reader, writer = self._reader, self._writer
        assert reader and writer
        try:
            while self._writer is writer and self.connected:
                try:
                    data = await read_one_message(reader, timeout)
                except SpaMessageError as err:
                    _LOGGER.debug("%s ## %s", self._host, err)
                    silent_windows = 0  # bytes arrived, so the link isn't silent
                    continue
                except asyncio.IncompleteReadError:
                    # The spa closed the connection (EOF). Every further read
                    # would fail at once without yielding, spinning the event
                    # loop, so stop and let the monitor reconnect.
                    _LOGGER.debug("%s -- connection closed by spa", self._host)
                    break
                except TimeoutError:
                    # with tear-down enabled, probe every silent window, so a
                    # connection is never torn down without the module being pinged
                    if (
                        tear_down_enabled
                        or not (sent := self._last_message_sent)
                        or sent + wait_time < localnow()
                    ):
                        self.emit(EVENT_UPDATE)
                        await self.send_device_present()
                    if tear_down_enabled:
                        silent_windows += 1
                        if silent_windows >= self._max_stale_windows:
                            _LOGGER.warning(
                                "%s ## %s consecutive silent windows (%ss each) "
                                "with no response — tearing down zombie socket",
                                self._host,
                                silent_windows,
                                timeout,
                            )
                            break
                    continue
                except OSError as ex:
                    # e.g. ConnectionResetError: the connection is unusable
                    _LOGGER.error("%s ## connection lost: %s", self._host, ex)
                    break
                except Exception as ex:  # pylint: disable=broad-except # noqa: BLE001
                    _LOGGER.error("%s ## %s", self._host, ex)
                    continue
                silent_windows = 0
                try:
                    self._process_message(data)
                except Exception:  # pylint: disable=broad-except
                    # one unparsable frame shouldn't end the listener
                    _LOGGER.exception(
                        "%s ## error processing message: %s", self._host, data.hex()
                    )
        finally:
            # close this listener's connection (if it's still the current one),
            # so `connected` turns False and the monitor reconnects
            if self._writer is writer:
                await self._close_writer()
        self.emit(EVENT_UPDATE)
        _LOGGER.debug("%s -- stopped listening", self._host)

    def _process_message(self, data: bytes) -> None:
        """Process a message."""
        self._last_message_received = localnow()
        message_type = self._log_message(data)
        data = data[4:-1]

        if message_type == MessageType.STATUS_UPDATE:
            self._parse_status_update(data)
        elif message_type == MessageType.MODULE_IDENTIFICATION:
            self._parse_module_identification(data)
        elif message_type == MessageType.FILTER_CYCLE:
            self._parse_filter_cycle(data)
        elif message_type == MessageType.FAULT_LOG:
            self._parse_fault_log(data)
        elif message_type == MessageType.DEVICE_CONFIGURATION:
            self._parse_device_configuration(data)
        elif message_type == MessageType.SETUP_PARAMETERS:
            self._parse_setup_parameters(data)
        elif message_type == MessageType.SYSTEM_INFORMATION:
            self._parse_system_information(data)
        elif message_type in (
            MessageType.CHROMAZONE_STATUS,
            MessageType.CHROMAZONE_CONFIGURATION,
            MessageType.CHROMAZONE_PALETTE,
        ):
            self._process_chromazone(message_type, data)

    def _process_chromazone(self, message_type: MessageType, data: bytes) -> None:
        """Process a Chromazone message; Chromazone exists once one arrives."""
        if (chromazone := self._chromazone) is None:
            chromazone = self._chromazone = Chromazone(self._host)
            _LOGGER.debug("%s -- Chromazone lighting detected", self._host)
        if message_type == MessageType.CHROMAZONE_STATUS:
            changed = chromazone.update_status(data)
            self._request_missing_chromazone_parts(chromazone)
        elif message_type == MessageType.CHROMAZONE_CONFIGURATION:
            changed = chromazone.update_configuration(data)
            if chromazone.raw_configuration == data:  # accepted, new or unchanged
                self._chromazone_received.add(message_type)
        else:
            changed = chromazone.update_palette(data)
            if chromazone.raw_palette == data:
                self._chromazone_received.add(message_type)
        if changed:
            self.emit(EVENT_UPDATE)

    def _request_missing_chromazone_parts(self, chromazone: Chromazone) -> None:
        """Ask for a missing configuration or palette, paced by status messages.

        Only spas that send Chromazone status are asked. The first request goes
        out on the first status of each connection, so changes made while
        disconnected are picked up; a lost reply is asked for again a few status
        messages later, a limited number of times (some spas never reply). Until
        a reply arrives, the values from the last connection are kept.
        """
        count = self._chromazone_status_count
        self._chromazone_status_count += 1
        received = self._chromazone_received
        configuration = MessageType.CHROMAZONE_CONFIGURATION not in received
        palette = MessageType.CHROMAZONE_PALETTE not in received
        if (
            (configuration or palette)
            and count % CHROMAZONE_REQUEST_INTERVAL == 0
            and self._chromazone_request_attempts < CHROMAZONE_REQUEST_ATTEMPTS
        ):
            self._chromazone_request_attempts += 1
            asyncio.ensure_future(
                self.request_chromazone_configuration(configuration, palette)
            )

    def _parse_device_configuration(self, data: bytes) -> None:
        """Parse a device configuration message.

        Device configuration messages have a length of 6 bytes with the following information:

        Byte  | Data
        ---------------------------
        00    | P4P3P2P1 - Pumps 1-4
        01    | P6P7P8P5 - Pumps 5-8
        02    | L4L3L2L1 - Lights 1-4
        03    | CxxxB2B1 - circulation pump, blowers 1-2
        04    | xMMMAAAA - mister 1-3, aux 1-4
        05    | ?
        """
        if not self._device_configuration_loaded:

            def _add_controls(control_type: ControlType, on_states: list[int]) -> None:
                self._controls.extend(
                    SpaControl(
                        self,
                        control_type,
                        state + 1,
                        index if len(on_states) > 1 else None,
                    )
                    for index, state in enumerate(on_states)
                    if state > 0
                )

            pumps = [
                *byte_parser(data[0], count=4, bits=2),  # pumps 1-4
                data[1] & 0x03,  # pump 5
                data[1] >> 6 & 0x03,  # pump 6
                data[1] >> 4 & 0x03,  # pump 7
                data[1] >> 2 & 0x03,  # pump 8
            ]
            lights = byte_parser(data[2], count=4, bits=2)
            circulation_pump = data[3] >> 7  # only one
            blowers = byte_parser(data[3], count=2, bits=2)
            auxs = byte_parser(data[4], count=4)
            misters = byte_parser(data[4], offset=4, count=3)

            _add_controls(ControlType.PUMP, pumps)
            _add_controls(ControlType.LIGHT, lights)
            _add_controls(ControlType.CIRCULATION_PUMP, [circulation_pump])
            _add_controls(ControlType.BLOWER, blowers)
            _add_controls(ControlType.AUX, auxs)
            _add_controls(ControlType.MISTER, misters)

            self._device_configuration_loaded = True
            self._check_configuration_loaded()

    def _parse_fault_log(self, data: bytes) -> None:
        """Parse a fault log message.

        Fault log messages have a length of 10 bytes with the following information:

        Byte  | Data
        ---------------------------
        00    | fault count
        01    | entry number
        02    | message code
        03    | days ago
        04    | time hour
        05    | time minute
        06    | flags
        07    | target temperature
        08    | sensor A temperature
        09    | sensor B temperature
        """
        self._fault = FaultLog(*(*data, self.get_current_time()))

    def _parse_filter_cycle(self, data: bytes) -> None:
        """Parse a filter cycle message.

        Filter cycle messages have a length of 8 bytes with the following information:

        Byte  | Data
        ---------------------------
        00    | filter cycle 1 start hour
        01    | filter cycle 1 start minute
        02    | filter cycle 1 duration hours
        03    | filter cycle 1 duration minutes
        04    | filter cycle 2 enabled and start hour
        05    | filter cycle 2 start minute
        06    | filter cycle 2 duration hours
        07    | filter cycle 2 duration minutes
        """
        self._filter_cycle_1_start = time(data[0], data[1])
        self._filter_cycle_1_duration = timedelta(hours=data[2], minutes=data[3])
        self._filter_cycle_1_end = calculate_time(
            self._filter_cycle_1_start, self._filter_cycle_1_duration
        )

        self._filter_cycle_2_enabled = bool(data[4] >> 7)
        self._filter_cycle_2_start = time(data[4] & 0x7F, data[5])
        self._filter_cycle_2_duration = timedelta(hours=data[6], minutes=data[7])
        self._filter_cycle_2_end = calculate_time(
            self._filter_cycle_2_start, self._filter_cycle_2_duration
        )

        self._filter_cycle_loaded = True
        self._check_configuration_loaded()

    def _parse_module_identification(self, data: bytes) -> None:
        """Parse a module identification message.

        Module identification messages have a length of 25 bytes with the following information:

        Byte  | Data
        ---------------------------
        00-02 | ? ? ?
        03-08 | mac address
        09-24 | iDigi device id (used to communicate with Balboa cloud API)
        """
        self._mac_address = ":".join(f"{x:02x}" for x in data[3:9])
        idigi_device_id = "-".join(data[i : i + 4].hex() for i in range(9, 25, 4))
        self._idigi_device_id = idigi_device_id.upper()
        self._module_identification_loaded = True
        self._check_configuration_loaded()

    def _parse_setup_parameters(self, data: bytes) -> None:
        """Parse a setup parameters message.

        Setup parameters messages have a length of 9 bytes with the following information:

        Byte  | Data
        ---------------------------
        00-01 | ? ?
        02    | low range minimum temperature in °F
        03    | low range maximum temperature in °F
        04    | high range minimum temperature in °F
        05    | high range maximum temperature in °F
        06    | ?
        07    | pump counter (add the number of "1"s from bit)
        08    | ?
        """
        if not self._setup_parameters_loaded:
            low, high = data[2], data[3]
            self._low_range = ((low, high), (to_celsius(low), to_celsius(high)))
            low, high = data[4], data[5]
            self._high_range = ((low, high), (to_celsius(low), to_celsius(high)))
            self._pump_count = sum(byte_parser(data[7]))
            self._setup_parameters_loaded = True
            self._check_configuration_loaded()

    def _parse_status_update(self, data: bytes, reprocess: bool = False) -> None:
        """Parse a status update message.

        Status update messages have a length of 24 bytes with the following information:

        Byte  | Data
        ---------------------------
        00    | spa state ?
        01    | initialization mode (0x03 = reminder)
        02    | current temperature
        03    | current hour
        04    | current minute
        05    | heat mode
        06    | reminder type, when initialization mode is 0x03
        07-08 | ? ?
        09    | temperature scale, time format, filter mode, accessibility type
        10    | temperature range, heating
        11    | pumps 1-4
        12    | pumps 5-8
        13    | circulation pump, blower state
        14    | lights 1-4
        15    | mister 1-3, aux 1-4
        16-19 | ? ? ? ?
        20    | target temperature
        21    | ?
        22    | wifi
        23    | ?
        """
        if data == self._previous_status and not reprocess:
            # No new information, so ignore it
            return

        self._previous_status = data
        self._state = SpaState(data[0])
        self._reminder = ReminderType(data[6]) if data[1] == 0x03 else ReminderType.NONE
        self._time_hour = data[3]
        self._time_minute = data[4]
        if not reprocess:
            now = localnow()
            device_time = now.replace(hour=self._time_hour, minute=self._time_minute)
            self._time_offset = device_time - now
        self._is_24_hour = (flag := data[9]) & 0x02 != 0
        if flag & 0x01 == 0:
            self._temperature_unit = TemperatureUnit.FAHRENHEIT
            divisor = 1
        else:
            self._temperature_unit = TemperatureUnit.CELSIUS
            divisor = 2
        temperature = None if (temperature := data[2]) == 255 else temperature / divisor
        self._temperature = temperature
        self._target_temperature = data[20] / divisor
        self._filter_cycle_1_running = flag & 0x04 != 0
        self._filter_cycle_2_running = flag & 0x08 != 0
        self._accessibility_type = ACCESSIBILITY_TYPE_MAP.get(
            flag & 0x30, AccessibilityType.ALL
        )
        self._temperature_range = ((flag := data[10]) >> 2) & 0x01
        self._update_control_states(
            ControlType.TEMPERATURE_RANGE, [self._temperature_range]
        )
        self._heat_state = HeatState(flag >> 4 & 0x03)
        light_states = byte_parser(data[14], count=4, bits=2, fn=lambda _: _ >> 1)
        self._update_control_states(ControlType.LIGHT, light_states)
        heat_mode = data[5] & 0x03
        self._update_control_states(ControlType.HEAT_MODE, [heat_mode])
        pump_states = byte_parser(data[11], count=4, bits=2)
        pump_states.extend(byte_parser(data[12], count=4, bits=2))
        self._update_control_states(ControlType.PUMP, pump_states)
        circulation_pump = (data[13] & 0x03) >> 1
        self._update_control_states(ControlType.CIRCULATION_PUMP, [circulation_pump])
        blower_states = byte_parser(data[13], 1, 2, 2)
        self._update_control_states(ControlType.BLOWER, blower_states)
        mister_states = byte_parser(data[15], count=3)
        self._update_control_states(ControlType.MISTER, mister_states)
        aux_states = byte_parser(data[15], offset=3, count=4)
        self._update_control_states(ControlType.AUX, aux_states)
        self._wifi_state = WiFiState(int((data[22] & 0xF0) / 16))

        if not self.configuration_loaded and not reprocess:
            self._check_configuration_loaded()

        self.emit(EVENT_UPDATE)

    def _update_control_states(
        self, control_type: ControlType, states: list[int]
    ) -> None:
        """Update the control states."""
        for index, state in enumerate(states):
            if control := next(
                (
                    control
                    for control in self.controls
                    if control.control_type == control_type
                    and (control.index == index or control.index is None)
                ),
                None,
            ):
                control.update(state)

    def _parse_system_information(self, data: bytes) -> None:
        """Parse a system information message.

        System information messages have a length of 21 bytes with the following information:

        Byte  | Data
        ---------------------------
        00-03 | software id (ssid) and version
        04-11 | model name
        12    | current setup
        13-16 | configuration signature
        17    | voltage
        18    | heater type
        19-20 | dip switch
        """
        self._software_version = f"M{data[0]}_{data[1]} V{data[2]}.{data[3]}"
        self._model = "".join(map(chr, data[4:12])).strip()
        self._current_setup = data[12]
        self._configuration_signature = data[13:17].hex()
        self._voltage = 240 if data[17] == 0x01 else None
        self._heater_type = "standard" if data[18] == 0x0A else "unknown"
        self._dip_switch = f"{data[19]:08b}{data[20]:08b}"
        self._system_information_loaded = True
        self._check_configuration_loaded()

    def _log_message(self, data: bytes) -> MessageType:
        """Log message and return message type."""
        message_type = MessageType(data[3])
        if self._last_log_mesage != data:
            self._last_log_mesage = data
            _LOGGER.debug("%s -> %s: %s", self._host, message_type.name, data.hex())
        return message_type

    async def request_all_configuration(self, wait: bool = False) -> None:
        """Request the full spa configuration."""
        if not self._module_identification_loaded or not wait:
            await self.request_module_identification()
        if not self._system_information_loaded or not wait:
            await self.request_system_information()
        if not self._setup_parameters_loaded or not wait:
            await self.request_setup_parameters()
        if not self._device_configuration_loaded or not wait:
            await self.request_device_configuration()
        if not self._filter_cycle_loaded or not wait:
            await self.request_filter_cycle()
        if wait and not await self.async_configuration_loaded(3) and self.connected:
            await self.request_all_configuration(wait)

    async def request_chromazone_configuration(
        self, configuration: bool = True, palette: bool = True
    ) -> None:
        """Ask for the Chromazone configuration (0x33) and/or palette (0x34).

        The client does this itself once Chromazone status arrives. Spas with
        Chromazone reply to these the same way they reply to the topside panel.
        """
        parts = [
            part for part, wanted in ((0x00, configuration), (0x01, palette)) if wanted
        ]
        for part in parts:
            await self.send_message(
                MessageType.CHROMAZONE_COMMAND, 0x0E, 0x00, part, 0, 0, 0, 0, 0
            )

    async def request_device_configuration(self) -> None:
        """Request the device configuration."""
        await self.send_message(
            MessageType.REQUEST, SettingsCode.DEVICE_CONFIGURATION, 0x00, 0x01
        )

    async def request_fault_log(self, entry: int = 0xFF) -> None:
        """Request a fault log entry.

        entry: The fault log to retrieve, 0..23 or 0xFF (255) for the last fault
        """
        if not 0 <= entry < 24 and entry != 0xFF:
            raise ValueError(
                f"Invalid fault log entry: {entry} (expected 0–23 or 0xFF for the last fault)"
            )

        await self.send_message(
            MessageType.REQUEST, SettingsCode.FAULT_LOG, entry % 256, 0x00
        )

    async def request_filter_cycle(self) -> None:
        """Request the filter cycle."""
        await self.send_message(
            MessageType.REQUEST, SettingsCode.FILTER_CYCLE, 0x00, 0x00
        )

    async def request_module_identification(self) -> None:
        """Request the module identification."""
        await self.send_device_present()

    async def request_setup_parameters(self) -> None:
        """Request the system information."""
        await self.send_message(
            MessageType.REQUEST, SettingsCode.SETUP_PARAMETERS, 0x00, 0x00
        )

    async def request_system_information(self) -> None:
        """Request the system information."""
        await self.send_message(
            MessageType.REQUEST, SettingsCode.SYSTEM_INFORMATION, 0x00, 0x00
        )

    async def send_device_present(self) -> None:
        """Send a device present message."""
        await self.send_message(MessageType.DEVICE_PRESENT)

    async def send_message(
        self, message_type: MessageType | None, *message: int
    ) -> None:
        """Send a message to the spa with variable length."""
        if not self.connected:
            return
        if not message_type:
            message_type = MessageType.UNKNOWN
        prefix = [*MESSAGE_SEND, message_type.value] if message_type else []
        message_data = [*prefix, *message]
        message_length = len(message_data) + 2
        data = bytearray(message_length + 2)
        data[0] = MESSAGE_DELIMETER
        data[1] = message_length
        data[2:message_length] = message_data
        data[-2] = calculate_checksum(data[1:message_length])
        data[-1] = MESSAGE_DELIMETER

        _LOGGER.debug(
            "%s <- %s%s: %s",
            self._host,
            message_type.name,
            f"_{SettingsCode(data[5]).name}"
            if message_type == MessageType.REQUEST
            else "",
            data[1:-1].hex(),
        )
        try:
            assert self._writer
            self._writer.write(data)
            await self._writer.drain()
            self._last_message_sent = localnow()
        except Exception as ex:  # pylint: disable=broad-except # noqa: BLE001
            _LOGGER.error("%s ## error sending message: %s", self._host, ex)

    async def __aenter__(self) -> Self:
        """Connect and start listening for messages."""
        if not await self._connect():
            raise SpaConnectionError()
        return self

    async def __aexit__(self, *exctype: object) -> None:
        """Disconnect."""
        await self.disconnect()

    async def clear_notifications(self) -> None:
        """Clear the spa's active notifications and reminders."""
        await self.send_message(
            MessageType.TOGGLE_STATE, ToggleItemCode.CLEAR_NOTIFICATION
        )

    async def configure_filter_cycle(
        self,
        filter_cycle: int,
        *,
        start: time | None = None,
        end: time | None = None,
        duration: timedelta | None = None,
        enabled: bool | None = None,
    ) -> None:
        """Configure a filter cycle."""
        if filter_cycle not in (1, 2):
            raise ValueError(f"Invalid filter cycle: {filter_cycle} (expected 1 or 2)")
        if all(value is None for value in (start, end, duration, enabled)):
            raise ValueError(
                "At least one of start, end, duration, or enabled must be provided"
            )
        if duration is not None and end is not None:
            raise ValueError("Only one of end or duration should be provided")
        if filter_cycle == 1:
            if all(value is None for value in (start, end, duration)):
                raise ValueError(
                    "Filter cycle 1 requires at least one of start, end, or duration"
                )
            if enabled is False:
                raise ValueError("Filter cycle 1 cannot be disabled")
        if duration is not None and not timedelta(minutes=15) <= duration <= timedelta(
            hours=24
        ):
            raise ValueError(
                f"Invalid duration: {duration} (must be between 15 minutes and 24 hours)"
            )

        start = start or getattr(self, f"filter_cycle_{filter_cycle}_start")
        if start is None:
            raise ValueError("A valid start time could not be determined")

        if end is None:
            if duration is None:
                end = getattr(self, f"filter_cycle_{filter_cycle}_end")
            else:
                end = calculate_time(start, duration)

        if end is None:
            raise ValueError("A valid end time/duration could not be determined")

        # 1440 = 24 hours
        minutes = 1440 if start == end else calculate_time_difference(start, end)

        if not 15 <= minutes <= 1440:  # one more sanity check
            raise ValueError(
                f"Invalid duration: {timedelta(minutes=minutes)} (must be between 15 minutes and 24 hours)"
            )

        duration_hours, duration_minutes = divmod(minutes, 60)

        params: dict[str, Any] = {
            f"filter_cycle_{filter_cycle}_hour": start.hour,
            f"filter_cycle_{filter_cycle}_minute": start.minute,
            f"filter_cycle_{filter_cycle}_duration_hours": duration_hours,
            f"filter_cycle_{filter_cycle}_duration_minutes": duration_minutes,
        }

        if filter_cycle == 2 and enabled is not None:
            params["filter_cycle_2_enabled"] = enabled

        await self.set_filter_cycle(**params)

    async def set_filter_cycle(
        self,
        filter_cycle_1_hour: int | None = None,
        filter_cycle_1_minute: int | None = None,
        filter_cycle_1_duration_hours: int | None = None,
        filter_cycle_1_duration_minutes: int | None = None,
        filter_cycle_2_enabled: bool | None = None,
        filter_cycle_2_hour: int | None = None,
        filter_cycle_2_minute: int | None = None,
        filter_cycle_2_duration_hours: int | None = None,
        filter_cycle_2_duration_minutes: int | None = None,
    ) -> None:
        """Set the filter cycle."""
        values = (
            filter_cycle_1_hour,
            filter_cycle_1_minute,
            filter_cycle_1_duration_hours,
            filter_cycle_1_duration_minutes,
            filter_cycle_2_enabled,
            filter_cycle_2_hour,
            filter_cycle_2_minute,
            filter_cycle_2_duration_hours,
            filter_cycle_2_duration_minutes,
        )
        if all(value is None for value in values):
            return

        old_cycle_1_duration = divmod(self.filter_cycle_1_duration.seconds // 60, 60)
        old_cycle_2_duration = divmod(self.filter_cycle_2_duration.seconds // 60, 60)
        enabled = default(filter_cycle_2_enabled, self.filter_cycle_2_enabled) << 7

        def _time_attr(_prop: str, _attr: str) -> int | Callable[[], int]:
            def getter() -> int:
                if (_time := getattr(self, _prop, None)) is None:
                    raise ValueError(
                        f"Unable to get {_attr} from {_prop} because it is {_time}"
                    )
                return cast(int, getattr(_time, _attr))

            return getter

        # fmt: off
        message = [
            default(filter_cycle_1_hour, _time_attr("filter_cycle_1_start", "hour")),
            default(filter_cycle_1_minute, _time_attr("filter_cycle_1_start", "minute")),
            default(filter_cycle_1_duration_hours, old_cycle_1_duration[0]),
            default(filter_cycle_1_duration_minutes, old_cycle_1_duration[1]),
            enabled | default(filter_cycle_2_hour, _time_attr("filter_cycle_2_start", "hour")),
            default(filter_cycle_2_minute, _time_attr("filter_cycle_2_start", "minute")),
            default(filter_cycle_2_duration_hours, old_cycle_2_duration[0]),
            default(filter_cycle_2_duration_minutes, old_cycle_2_duration[1]),
        ]
        # fmt: on

        await self.send_message(MessageType.FILTER_CYCLE, *message)
        await self.request_filter_cycle()

    async def set_temperature(self, temperature: float) -> None:
        """Set the target temperature."""
        valid_temps = (self._low_range, self._high_range)[self._temperature_range]
        low, high = valid_temps[self._temperature_unit]
        if not low <= temperature <= high:
            raise ValueError(
                f"Invalid temperature: {temperature} (expected {low}..{high})"
            )
        if self._temperature_unit == TemperatureUnit.CELSIUS:
            temperature *= 2
        await self.send_message(MessageType.SET_TEMPERATURE, int(temperature))

    async def set_temperature_range(self, temperature_range: LowHighRange) -> None:
        """Set the temperature range."""
        if self._temperature_range == temperature_range:
            return
        await self.send_message(
            MessageType.TOGGLE_STATE, ToggleItemCode.TEMPERATURE_RANGE
        )

    async def set_temperature_unit(self, unit: TemperatureUnit) -> None:
        """Set the temperature unit."""
        await self.send_message(MessageType.SET_TEMPERATURE_UNIT, 0x01, unit.value)

    async def set_time(
        self, hour: int, minute: int, is_24_hour: bool | None = None
    ) -> None:
        """Set the time."""
        try:
            time(hour, minute)
        except ValueError as err:
            raise ValueError(f"Invalid time format: {hour}:{minute}") from err
        if is_24_hour is None:
            is_24_hour = self._is_24_hour
        await self.send_message(MessageType.SET_TIME, (is_24_hour << 7) | hour, minute)

    async def set_24_hour_time(self, is_24_hour: bool) -> None:
        """Set the 24-hour time."""
        await self.set_time(self._time_hour, self._time_minute, is_24_hour)

    @classmethod
    async def discover(
        cls, return_once_found: bool = False, *, timeout: int = 10
    ) -> list[SpaClient]:
        """Discover spas on the network within a specified timeout.

        If return_once_found is True, the first spa found will stop the scan.
        """
        spas = await async_discover(return_once_found, timeout=timeout)
        return [cls(spa.address, mac_address=spa.mac_address) for spa in spas]
