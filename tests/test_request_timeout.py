"""The API client gives up on a server that accepts a request and never answers.

Against a real local server: Home Assistant's shared session would otherwise
wait 5 minutes, holding the poll (or the setup step) that long.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant

from custom_components.haikubox.api import (
    REQUEST_TIMEOUT,
    CannotConnect,
    HaikuboxApiClient,
    HaikuboxApiError,
    async_get_device_info,
)

_SHORT = aiohttp.ClientTimeout(total=0.2)


@pytest.fixture
async def stalled_base(socket_enabled) -> AsyncIterator[str]:
    """A server that accepts every request and never replies, as API_BASE."""
    release = asyncio.Event()

    async def stall(request: web.Request) -> web.Response:
        await release.wait()
        return web.Response()

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", stall)
    server = TestServer(app)
    await server.start_server()
    base = str(server.make_url("")).rstrip("/")
    with (
        patch("custom_components.haikubox.api.API_BASE", base),
        patch("custom_components.haikubox.api.REQUEST_TIMEOUT", _SHORT),
    ):
        yield base
    release.set()
    await server.close()


def test_timeout_is_a_minute() -> None:
    assert REQUEST_TIMEOUT.total == 60


async def test_poll_request_times_out(stalled_base: str) -> None:
    async with aiohttp.ClientSession() as session:
        client = HaikuboxApiClient(session, "100000003d7c9f2b")
        with pytest.raises(HaikuboxApiError, match="timed out"):
            await asyncio.wait_for(client.fetch_daily_count("2026-06-01"), timeout=5)


async def test_setup_lookup_times_out(hass: HomeAssistant, stalled_base: str) -> None:
    async with aiohttp.ClientSession() as session:
        with (
            patch("custom_components.haikubox.api.async_get_clientsession", return_value=session),
            pytest.raises(CannotConnect),
        ):
            await asyncio.wait_for(async_get_device_info(hass, "100000003d7c9f2b"), timeout=5)
