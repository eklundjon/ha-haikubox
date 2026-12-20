from __future__ import annotations

import logging
import os
from pathlib import Path

import aiohttp
from homeassistant.core import HomeAssistant

from .const import CACHE_DIR_NAME, CACHE_URL_BASE, IMAGES_BASE, MAX_IMAGE_DOWNLOAD_BYTES
from .download import DownloadTooLarge, read_capped

_LOGGER = logging.getLogger(__name__)


class ImageCache:
    """Downloads species photos once and serves them from the integration's
    own static path (see CACHE_URL_BASE) rather than HA's /local.

    An in-memory index of cached sp_codes is built once at startup so
    URL lookups never touch the filesystem afterwards.
    """

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession) -> None:
        self._hass = hass
        self._session = session
        self._dir: Path = Path(hass.config.path(CACHE_DIR_NAME))
        self._cached: set[str] = set()

    async def async_init(self) -> None:
        """Create the cache dir and index existing files (one executor hop)."""
        await self._hass.async_add_executor_job(self._index)

    def _index(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        for p in self._dir.glob("*.jpeg"):
            self._cached.add(p.stem)
        # A write interrupted by a restart (see _write): never served.
        for p in self._dir.glob("*.jpeg.tmp"):
            p.unlink(missing_ok=True)

    def url_for(self, sp_code: str) -> str | None:
        """Local cached image URL if available, else the remote S3 URL.

        Mirrors async_fetch's fallback so the list cards show the photo
        instead of a placeholder before it has been cached locally. None
        only when there is no species code at all.
        """
        if not sp_code:
            return None
        if sp_code in self._cached:
            return f"{CACHE_URL_BASE}/{sp_code}.jpeg"
        return f"{IMAGES_BASE}/{sp_code}.jpeg"

    async def async_fetch(self, sp_code: str) -> str:
        """Return a URL for the species image, downloading it if needed."""
        if sp_code in self._cached:
            return f"{CACHE_URL_BASE}/{sp_code}.jpeg"

        local_path = self._dir / f"{sp_code}.jpeg"
        url = f"{IMAGES_BASE}/{sp_code}.jpeg"
        try:
            async with self._session.get(url) as resp:
                if resp.status != 200:
                    _LOGGER.debug("No image for %s (HTTP %s)", sp_code, resp.status)
                    return url
                data = await read_capped(resp, MAX_IMAGE_DOWNLOAD_BYTES)
            await self._hass.async_add_executor_job(self._write, local_path, data)
        except (aiohttp.ClientError, OSError, DownloadTooLarge) as err:  # OSError covers TimeoutError
            _LOGGER.debug("Could not cache image for %s: %s", sp_code, err)
            return url
        self._cached.add(sp_code)
        return f"{CACHE_URL_BASE}/{sp_code}.jpeg"

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        """Write the photo to a temporary file and move it into place, so a
        crash mid-write can't leave a truncated photo to be served forever."""
        tmp = path.with_name(f"{path.name}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
