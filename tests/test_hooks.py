"""Tests for the hooks a subclass can override."""

from __future__ import annotations

import asyncio

import pytest

from pybalboa import SpaClient

from .conftest import HOST, SpaServer


class ListenOnlyClient(SpaClient):
    """A client that requests nothing and needs only a status update."""

    connections_opened = 0

    async def _open_connection(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Count the connections."""
        self.connections_opened += 1
        return await super()._open_connection()

    async def _send_initial_requests(self) -> None:
        """Send nothing."""

    def _is_configured(self) -> bool:
        """Return `True` after the first status update."""
        return self._previous_status is not None


@pytest.mark.asyncio
async def test_hooks_listen_only(bfbp20s: SpaServer) -> None:
    """A subclass can connect and be configured without sending anything."""
    async with ListenOnlyClient(HOST, bfbp20s.port) as spa:
        assert await spa.async_configuration_loaded(5)
        assert spa.connections_opened == 1
        assert spa.temperature is not None
    assert not bfbp20s.received_messages


@pytest.mark.asyncio
async def test_hooks_run_on_reconnect(bfbp20s_dropping: SpaServer) -> None:
    """Every reconnect goes through the connection hook."""
    async with ListenOnlyClient(HOST, bfbp20s_dropping.port) as spa:
        async with asyncio.timeout(8):
            while spa.connections_opened < 2:
                await asyncio.sleep(0.05)
