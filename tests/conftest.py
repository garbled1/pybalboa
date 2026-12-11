"""Conftest."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Callable
from typing import Any

import pytest

from pybalboa.client import MESSAGE_DELIMETER_BYTE
from pybalboa.enums import MessageType, SettingsCode
from pybalboa.utils import read_one_message

HOST = "localhost"

MODULE_IDENTIFICATION = "TEST"


def load_spa_from_json(name: str) -> Any:
    """Load spa from json file."""
    with open(f"tests/fixtures/{name}.json", encoding="utf-8") as file:
        return json.load(file)


@pytest.fixture()
async def bfbp20s(
    spa_server: Callable[[int, str], AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Mock a BFBP20S spa."""
    async for server in spa_server(unused_tcp_port, "bfbp20s"):
        yield server


@pytest.fixture()
async def bp501g1(
    spa_server: Callable[[int, str], AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Mock a BP501G1 spa."""
    async for server in spa_server(unused_tcp_port, "bp501g1"):
        yield server


@pytest.fixture()
async def lpi501st(
    spa_server: Callable[[int, str], AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Mock a LPI501ST spa."""
    async for server in spa_server(unused_tcp_port, "lpi501st"):
        yield server


@pytest.fixture()
async def mxbp20(
    spa_server: Callable[[int, str], AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Mock a MXBP20 spa."""
    async for server in spa_server(unused_tcp_port, "mxbp20"):
        yield server


@pytest.fixture()
async def bp6013g1(
    spa_server: Callable[[int, str], AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Mock a BP6013G1 spa."""
    async for server in spa_server(unused_tcp_port, "bp6013g1"):
        yield server


@pytest.fixture()
async def bfbp20s_silent(
    spa_server: Callable[..., AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Zombie server: accepts TCP but never sends a byte."""
    async for server in spa_server(unused_tcp_port, "bfbp20s", silent_from_start=True):
        yield server


@pytest.fixture()
async def bfbp20s_silent_after(
    spa_server: Callable[..., AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Server that responds for 1 second, then goes silent without closing."""
    async for server in spa_server(unused_tcp_port, "bfbp20s", silent_after=1.0):
        yield server


@pytest.fixture()
async def mqbp20ux(
    spa_server: Callable[[int, str], AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Mock a MQBP20UX spa with Chromazone lighting (zone A colour, B white, C status)."""
    async for server in spa_server(unused_tcp_port, "mqbp20ux"):
        yield server


@pytest.fixture()
async def mqbp20ux_status_pro(
    spa_server: Callable[[int, str], AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Mock a MQBP20UX spa with Chromazone (garbled1/pybalboa#26).

    Zones A and B are off and zone C is a status indicator; it never sent a
    configuration or palette, so this server doesn't answer those requests.
    """
    async for server in spa_server(unused_tcp_port, "mqbp20ux_status_pro"):
        yield server


@pytest.fixture(name="spa_server")
def spa_server_factory() -> Callable[..., AsyncGenerator[SpaServer, None]]:
    """
    Provides a factory that creates and starts a SpaServer for a given fixture name and port.

    Returns:
        A factory function accepting (unused_tcp_port, fixture_name, **kwargs)
        and yielding a started SpaServer instance. Extra kwargs are forwarded
        to SpaServer (e.g. ``silent_after=0.5`` or ``drop_after=0.3``).
    """

    async def _factory(
        unused_tcp_port: int, fixture_name: str, **kwargs: Any
    ) -> AsyncGenerator[SpaServer, None]:
        messages = load_spa_from_json(fixture_name)
        spa = SpaServer(unused_tcp_port, messages, **kwargs)
        task = asyncio.create_task(spa.start_server())
        await asyncio.wait_for(spa.ready.wait(), 5)

        try:
            yield spa
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return _factory


CHROMAZONE_REQUESTS = {0x00: "chromazone_configuration", 0x01: "chromazone_palette"}


class SpaServer:
    """Test server that simulates a spa device."""

    def __init__(
        self,
        port: int,
        messages: dict[str, str],
        *,
        silent_from_start: bool = False,
        silent_after: float | None = None,
        drop_after: float | None = None,
        drop_mode: str = "close",
    ) -> None:
        """Initialize the spa server.

        silent_from_start:
            Accept the TCP connection but never send a byte. Simulates the
            BWA 50350 pathology where a zombie handshake is treated as
            success.
        silent_after:
            Behave normally until ``silent_after`` seconds after the
            connection is accepted, then stop responding to anything.
            Simulates the 50350's "streams for ~30s then goes silent
            without closing the socket" pattern.
        drop_after:
            Serve normally for ``drop_after`` seconds, then end the connection
            from the spa side: ``drop_mode="eof"`` half-closes it (the client
            sees EOF while the transport stays open), ``"close"`` closes it.
        """
        self.port = port
        self.messages = messages
        self.received_messages: list[bytes] = []
        self._silent_from_start = silent_from_start
        self._silent_after = silent_after
        self._drop_after = drop_after
        self._drop_mode = drop_mode
        self.connections = 0
        self.ready = asyncio.Event()
        # number of replies to leave out, per message key
        self.drop_replies: dict[str, int] = {}

    async def start_server(self) -> None:
        """Start the async TCP server."""
        server = await asyncio.start_server(self.handle_message, HOST, self.port)

        addr = server.sockets[0].getsockname()
        print(f"SERVER: Serving on {addr[0:2]}")
        self.ready.set()

        async with server:
            await server.serve_forever()

    async def handle_message(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle a client connection."""
        self.connections += 1
        try:
            if self._drop_after is None:
                await self._serve(reader, writer)
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._serve(reader, writer), self._drop_after)
            if self._drop_mode == "eof":
                writer.write_eof()
                await reader.read()  # wait for the client to close its side
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # the client went away
        finally:
            # always close our end: on Python 3.12, Server.wait_closed() waits
            # for every connection's transport, so an open one hangs teardown
            writer.close()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Reply to the client like a spa would."""
        loop = asyncio.get_event_loop()
        connected_at = loop.time()
        if self._silent_from_start:
            # Zombie mode: hold the socket open, never send a byte, until the
            # client closes its side.
            await reader.read()
            return
        timeout = 1
        while True:
            try:
                data = await read_one_message(reader, timeout)
                self.received_messages.append(data)
                message_type = MessageType(data[3])
            except TimeoutError:
                message_type = MessageType.STATUS_UPDATE

            if (
                self._silent_after is not None
                and (loop.time() - connected_at) >= self._silent_after
            ):
                # Post-silence: consume input but never reply.
                continue

            message = None
            if message_type == MessageType.STATUS_UPDATE:
                message = self.messages["status_update"]
                if chromazone := self.messages.get("chromazone_status"):
                    message += MESSAGE_DELIMETER_BYTE.hex() * 2 + chromazone
            elif message_type == MessageType.CHROMAZONE_COMMAND:
                if data[4] == 0x0E:  # configuration (00) or palette (01) request
                    key = CHROMAZONE_REQUESTS.get(data[6])
                    if key and self.drop_replies.get(key, 0):
                        self.drop_replies[key] -= 1  # simulate a lost reply
                    elif key:
                        message = self.messages.get(key)
            elif message_type == MessageType.DEVICE_PRESENT:
                message = self.messages["module_identification"]
            elif message_type == MessageType.REQUEST:
                settings_code = SettingsCode(data[4])
                message = self.messages.get(settings_code.name.lower())

            if message:
                print(message)
                writer.write(
                    MESSAGE_DELIMETER_BYTE
                    + bytes.fromhex(message)
                    + MESSAGE_DELIMETER_BYTE
                )
                await writer.drain()


def live_tasks(name: str) -> list[asyncio.Task]:
    """Return the running tasks whose coroutine name ends with ``name``."""
    return [
        task
        for task in asyncio.all_tasks()
        if not task.done() and task.get_coro().__qualname__.endswith(name)  # type: ignore[union-attr]
    ]


@pytest.fixture(params=["eof", "close"])
async def bfbp20s_dropping(
    request: pytest.FixtureRequest,
    spa_server: Callable[..., AsyncGenerator[SpaServer, None]],
    unused_tcp_port: int,
) -> AsyncGenerator[SpaServer, None]:
    """Server that ends every connection after 0.3s, by EOF or by closing it."""
    async for server in spa_server(
        unused_tcp_port, "bfbp20s", drop_after=0.3, drop_mode=request.param
    ):
        yield server
