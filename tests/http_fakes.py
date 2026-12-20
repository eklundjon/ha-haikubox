"""A stand-in for aiohttp's response, for the photo and clip cache tests."""

from __future__ import annotations

from collections.abc import AsyncIterator

_UNSET = object()


class _Content:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.bytes_read = 0

    async def iter_chunked(self, n: int) -> AsyncIterator[bytes]:
        for i in range(0, len(self._body), n):
            chunk = self._body[i : i + n]
            self.bytes_read += len(chunk)
            yield chunk


class FakeResponse:
    """Streams `body` in chunks. Content-Length is the body's length unless
    given, and None means the header is missing."""

    def __init__(self, status: int, body: bytes = b"", content_length=_UNSET) -> None:
        self.status = status
        self.content = _Content(body)
        self.content_length = len(body) if content_length is _UNSET else content_length

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None
