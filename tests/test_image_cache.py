"""Tests for ImageCache.async_fetch (download / cache / fallback)."""

from __future__ import annotations

import aiohttp
import pytest
from homeassistant.core import HomeAssistant

from custom_components.haikubox import image_cache
from custom_components.haikubox.const import CACHE_URL_BASE, IMAGES_BASE
from custom_components.haikubox.image_cache import ImageCache

from .http_fakes import FakeResponse as _Resp


class _Session:
    """Answers every request with `resp`, or raises `exc`; records the URLs."""

    def __init__(self, resp: _Resp | None = None, exc: Exception | None = None):
        self._resp = resp
        self._exc = exc
        self.urls: list[str] = []

    def get(self, url):
        self.urls.append(url)
        if self._exc is not None:
            raise self._exc
        return self._resp


def _fresh(hass: HomeAssistant, session) -> ImageCache:
    # The test config dir is shared/persistent; start from a clean image dir so
    # stale .jpeg files don't get indexed as already-cached.
    ic = ImageCache(hass, session)
    ic._dir.mkdir(parents=True, exist_ok=True)
    for p in ic._dir.glob("*.jpeg"):
        p.unlink()
    return ic


async def test_fetch_caches_on_200(hass: HomeAssistant) -> None:
    session = _Session(_Resp(200, b"jpegbytes"))
    ic = _fresh(hass, session)
    await ic.async_init()

    url = await ic.async_fetch("amerob")

    assert session.urls == ["https://haikubox-images.s3.amazonaws.com/amerob.jpeg"]
    assert url == f"{CACHE_URL_BASE}/amerob.jpeg"
    assert "amerob" in ic._cached
    assert (ic._dir / "amerob.jpeg").read_bytes() == b"jpegbytes"


async def test_fetch_returns_remote_on_non_200(hass: HomeAssistant) -> None:
    ic = _fresh(hass, _Session(_Resp(404)))
    await ic.async_init()

    url = await ic.async_fetch("brdowl")

    assert url == f"{IMAGES_BASE}/brdowl.jpeg"  # not rewritten to local
    assert "brdowl" not in ic._cached


@pytest.mark.parametrize("exc", [aiohttp.ClientError("boom"), TimeoutError()])
async def test_fetch_returns_remote_on_request_failure(hass: HomeAssistant, exc) -> None:
    """A failed download, including a timeout, falls back to the remote URL
    instead of failing the poll."""
    ic = _fresh(hass, _Session(exc=exc))
    await ic.async_init()
    assert await ic.async_fetch("norcar") == f"{IMAGES_BASE}/norcar.jpeg"


async def test_fetch_uses_cache_second_time(hass: HomeAssistant) -> None:
    ic = _fresh(hass, _Session(_Resp(200, b"x")))
    await ic.async_init()
    assert await ic.async_fetch("amerob") == f"{CACHE_URL_BASE}/amerob.jpeg"

    # second call must resolve from the in-memory cache without the session
    ic._session = None
    assert await ic.async_fetch("amerob") == f"{CACHE_URL_BASE}/amerob.jpeg"


async def test_disk_error_falls_back_to_remote(hass: HomeAssistant) -> None:
    """A photo that can't be written (here a read-only cache dir) falls back to
    the remote URL instead of failing the poll, and leaves no file behind."""
    ic = _fresh(hass, _Session(_Resp(200, b"jpegbytes")))
    await ic.async_init()
    ic._dir.chmod(0o500)
    try:
        assert await ic.async_fetch("cedwax") == f"{IMAGES_BASE}/cedwax.jpeg"
    finally:
        ic._dir.chmod(0o755)
    assert "cedwax" not in ic._cached
    assert not list(ic._dir.glob("cedwax.*"))


async def test_init_drops_an_interrupted_write(hass: HomeAssistant) -> None:
    """A temporary file left by a restart mid-write is removed, not indexed."""
    ic = _fresh(hass, _Session())
    (ic._dir / "amegfi.jpeg.tmp").write_bytes(b"half a ph")
    await ic.async_init()
    assert "amegfi" not in ic._cached
    assert not (ic._dir / "amegfi.jpeg.tmp").exists()


async def test_oversized_photo_falls_back_to_remote(hass: HomeAssistant, monkeypatch) -> None:
    monkeypatch.setattr(image_cache, "MAX_IMAGE_DOWNLOAD_BYTES", 8)
    ic = _fresh(hass, _Session(_Resp(200, b"far too many bytes")))
    await ic.async_init()
    assert await ic.async_fetch("bkcchi") == f"{IMAGES_BASE}/bkcchi.jpeg"
    assert "bkcchi" not in ic._cached
    assert not list(ic._dir.glob("bkcchi.*"))
