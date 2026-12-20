"""Size-capped downloads for the photo and clip caches."""

from __future__ import annotations

import aiohttp

_CHUNK_BYTES = 64 * 1024


class DownloadTooLarge(Exception):
    """A download passed its size cap."""


async def read_capped(resp: aiohttp.ClientResponse, max_bytes: int) -> bytes:
    """Read a response body, giving up once it passes `max_bytes`.

    Checks Content-Length first, then counts while streaming, since the header
    can be missing or wrong. Raises DownloadTooLarge, so a bad or hostile
    reply can't fill memory, and then the disk.
    """
    if resp.content_length is not None and resp.content_length > max_bytes:
        raise DownloadTooLarge(f"{resp.content_length} bytes, over the {max_bytes} cap")
    data = bytearray()
    async for chunk in resp.content.iter_chunked(_CHUNK_BYTES):
        data += chunk
        if len(data) > max_bytes:
            raise DownloadTooLarge(f"over the {max_bytes} byte cap")
    return bytes(data)
