"""Tests for the size-capped download helper."""

from __future__ import annotations

import pytest

from custom_components.haikubox.download import DownloadTooLarge, read_capped

from .http_fakes import FakeResponse


async def test_reads_a_body_within_the_cap() -> None:
    assert await read_capped(FakeResponse(200, b"x" * 1000), 1000) == b"x" * 1000


async def test_refuses_an_oversized_content_length_without_reading() -> None:
    resp = FakeResponse(200, b"x" * 1000)
    with pytest.raises(DownloadTooLarge):
        await read_capped(resp, 999)
    assert resp.content.bytes_read == 0


@pytest.mark.parametrize("length", [None, 10], ids=["no-header", "wrong-header"])
async def test_stops_streaming_past_the_cap(length) -> None:
    """Without a Content-Length, or with one that's wrong, the read stops a
    chunk past the cap instead of taking the whole body."""
    resp = FakeResponse(200, b"x" * (1024 * 1024), content_length=length)
    with pytest.raises(DownloadTooLarge):
        await read_capped(resp, 100 * 1024)
    assert resp.content.bytes_read <= 200 * 1024
