"""Tests for connection loss handling.

The Balboa Wi-Fi module regularly closes the TCP connection from its side
(EOF / half-close) or resets it. The client must neither spin in its listener
loop (which blocks the whole event loop of the host application) nor stop
reconnecting after the first reconnect.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

from pybalboa import SpaClient

from .conftest import HOST, SpaServer, live_tasks


async def _measure_loop_responsiveness(duration: float) -> float:
    """Return the largest gap between event loop iterations in seconds."""
    worst = 0.0
    end = time.monotonic() + duration
    last = time.monotonic()
    while time.monotonic() < end:
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst = max(worst, now - last)
        last = now
    return worst


@pytest.mark.asyncio
async def test_event_loop_not_blocked_on_connection_loss(
    bfbp20s_dropping: SpaServer,
) -> None:
    """The listener must not block the event loop when the spa drops us."""
    spa = SpaClient(HOST, bfbp20s_dropping.port)
    try:
        assert await spa.connect()
        worst_gap = await asyncio.wait_for(_measure_loop_responsiveness(1.5), 5)
        assert worst_gap < 0.5, f"event loop blocked for {worst_gap:.2f}s"
    finally:
        await asyncio.wait_for(spa.disconnect(), 5)


@pytest.mark.asyncio
async def test_reconnects_repeatedly(bfbp20s_dropping: SpaServer) -> None:
    """The client keeps reconnecting, with one monitor and one listener."""
    spa = SpaClient(HOST, bfbp20s_dropping.port)
    try:
        assert await spa.connect()
        deadline = time.monotonic() + 8
        while bfbp20s_dropping.connections < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        connections = bfbp20s_dropping.connections
        assert connections >= 3, f"only {connections} connections"
        # the monitor polls once a second, so a reconnect storm from
        # duplicate monitors would show up as many more connections
        await asyncio.sleep(2)
        assert bfbp20s_dropping.connections - connections <= 3
        assert len(live_tasks("_monitor")) == 1
        assert len(live_tasks("_start_listener")) <= 1
    finally:
        await asyncio.wait_for(spa.disconnect(), 5)
    assert not live_tasks("_monitor")
    assert not live_tasks("_start_listener")


@pytest.mark.asyncio
async def test_configuration_requests_do_not_pile_up(
    bfbp20s_dropping: SpaServer,
) -> None:
    """Reconnects replace, rather than add, configuration-request loops."""

    async def never_loaded(*_: object) -> bool:
        # long enough that a loop wakes up on the next connection, like the
        # real 3s wait does
        await asyncio.sleep(1)
        return False

    spa = SpaClient(HOST, bfbp20s_dropping.port)
    try:
        with patch.object(spa, "async_configuration_loaded", side_effect=never_loaded):
            assert await spa.connect()
            most = 0
            deadline = time.monotonic() + 8
            while bfbp20s_dropping.connections < 4 and time.monotonic() < deadline:
                most = max(most, len(live_tasks("request_all_configuration")))
                await asyncio.sleep(0.05)
            assert bfbp20s_dropping.connections >= 4
            assert most <= 1, f"{most} configuration-request loops at once"
    finally:
        await asyncio.wait_for(spa.disconnect(), 5)
    assert not live_tasks("request_all_configuration")
