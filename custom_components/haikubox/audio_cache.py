from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlparse

import aiofiles
import aiohttp
from homeassistant.core import HomeAssistant

from .const import (
    AUDIO_AAC_BITRATE,
    AUDIO_DETECTION_WINDOW_S,
    AUDIO_FFMPEG_TIMEOUT_S,
    AUDIO_NORM_MAX_GAIN_DB,
    AUDIO_SILENCE_FLOOR_DB,
    AUDIO_TRIM_PAD_S,
    CACHE_DIR_NAME,
    CACHE_URL_BASE,
    DEFAULT_AUDIO_NORM_TARGET,
    MAX_CLIP_DOWNLOAD_BYTES,
)
from .download import DownloadTooLarge, read_capped

_LOGGER = logging.getLogger(__name__)

_AAC_EXT = "m4a"


class AudioCache:
    """Downloads detection audio clips and serves them from the
    integration's own static path (see CACHE_URL_BASE).

    Haikubox's `/detections` `wav` is a FLAC behind a *presigned* URL (AWS S3
    or Backblaze B2) that expires in ~1 hour. Caching the clip locally makes
    "play the call" robust (survives expiry + restarts) and keeps the signed
    URL, which embeds a temporary credential, out of HA state entirely (we
    serve a stable local cache path instead).

    Clips are passed in as a clip reference (normalize.clip_ref): the `wav` URL,
    with `#t=<offset>` appended when the detection starts partway into a longer
    file. They're keyed by a hash of the object *path* plus that offset (the
    query/signature changes every fetch, the path doesn't), so the same
    detection maps to the same cached file across polls, and two detections
    sharing one 30 s file get a clip each. Bounded by a retention window + a
    size cap; an in-memory index of cached ids avoids re-downloading.

    With ffmpeg, each clip is trimmed to the detection's window (see
    AUDIO_TRIM_PAD_S), normalized, and stored as AAC (`<cid>.m4a`). The
    normalizing gain lifts the noise floor along with the call, and FLAC can't
    compress noise: a normalized FLAC came out 5-6x the size of the raw clip,
    where AAC at 64 kbps is about a sixth of that. AAC also plays in iOS
    notifications, which FLAC doesn't. Without ffmpeg (or if encoding fails)
    the raw FLAC is kept, untrimmed, as `<cid>.flac`.
    Older versions stored normalized FLAC; async_convert_legacy re-encodes
    those (and any raw ones) to AAC in the background, and both kinds are
    indexed and served meanwhile.

    Clips are namespaced per box under `audio/<serial>/`, so each box's
    retention window and size cap are independent and removing one box's cache
    never disturbs another's (unlike the image cache, which holds global
    Haikubox assets shared across boxes).
    """

    @staticmethod
    def dir_for(hass: HomeAssistant, serial: str) -> Path:
        """The per-box audio cache directory (`config/.haikubox_cache/audio/<serial>`)."""
        return Path(hass.config.path(CACHE_DIR_NAME, "audio", serial))

    def __init__(
        self,
        hass: HomeAssistant,
        session: aiohttp.ClientSession,
        serial: str,
        ffmpeg_bin: str | None = None,
        norm_target_db: float = DEFAULT_AUDIO_NORM_TARGET,
    ) -> None:
        self._hass = hass
        self._session = session
        self._serial = serial
        self._ffmpeg = ffmpeg_bin
        self._norm_target = norm_target_db
        self._dir: Path = self.dir_for(hass, serial)
        # Clip id -> file extension ("m4a", or "flac" for raw/older clips).
        self._cached: dict[str, str] = {}
        # Clips found to have no real signal (peak < AUDIO_SILENCE_FLOOR_DB) —
        # remembered so we don't re-download them every poll. Not persisted, so a
        # silent clip is re-checked once after a restart.
        self._silent: set[str] = set()
        # True while async_convert_legacy runs: the size cap waits, so it
        # doesn't delete the FLAC clips the conversion is about to shrink.
        self._converting = False

    async def async_init(self) -> None:
        """Create the cache dir and index existing files (one executor hop).

        Only called when audio is enabled, so this is also where we warn if
        ffmpeg is unavailable — otherwise the degradation (no normalization, no
        silence filtering) is silent and a user just hears quiet/empty clips.
        """
        if self._ffmpeg is None:
            _LOGGER.warning(
                'Audio ("play the call") is enabled but ffmpeg is unavailable — '
                "call recordings will play at their raw (quiet) level and silent "
                "clips won't be filtered out. Install ffmpeg, or enable Home "
                "Assistant's ffmpeg integration, to restore normalization."
            )
        await self._hass.async_add_executor_job(self._index)

    def _index(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        for p in self._clip_files():
            if "." in p.stem:
                # A download or encode interrupted by a restart
                # (<cid>.src.flac, <cid>.tmp.m4a): never served, so drop it.
                self._unlink(p)
            elif self._cached.get(p.stem) != _AAC_EXT:
                self._cached[p.stem] = p.suffix[1:]  # .m4a wins over .flac
        # A FLAC whose AAC twin exists was converted, but a restart came before
        # the FLAC was deleted.
        for cid, ext in self._cached.items():
            if ext == _AAC_EXT:
                twin = self._dir / f"{cid}.flac"
                if twin.exists():
                    self._unlink(twin)

    def _clip_files(self) -> list[Path]:
        return [*self._dir.glob("*.flac"), *self._dir.glob(f"*.{_AAC_EXT}")]

    def _clip_url(self, cid: str) -> str:
        return f"{CACHE_URL_BASE}/audio/{self._serial}/{cid}.{self._cached[cid]}"

    @staticmethod
    def split_ref(ref: str) -> tuple[str, float]:
        """Split a clip reference into (download URL, offset in seconds).

        The fragment is the first `#` (a signed query never holds a raw one).
        A missing or unreadable `t=` means offset 0.
        """
        url, _, fragment = ref.partition("#")
        offset = 0.0
        for part in fragment.split("&"):
            if part.startswith("t="):
                try:
                    offset = max(float(part[2:].split(",")[0]), 0.0)
                except ValueError:
                    offset = 0.0
        return url, offset

    @staticmethod
    def clip_id(wav_url: str | None) -> str | None:
        """Stable id for a clip from its reference: a hash of the object path,
        plus the offset when there is one (offset 0 hashes the path alone, so
        3 s clips keep the ids older versions gave them)."""
        if not wav_url:
            return None
        url, offset = AudioCache.split_ref(wav_url)
        path = urlparse(url).path
        if not path:
            return None
        key = f"{path}#t={offset:g}" if offset > 0 else path
        return hashlib.sha1(key.encode()).hexdigest()[:16]

    @staticmethod
    def _window(offset: float) -> list[str]:
        """ffmpeg input options that read only the detection's window."""
        start = max(offset - AUDIO_TRIM_PAD_S, 0.0)
        end = offset + AUDIO_DETECTION_WINDOW_S + AUDIO_TRIM_PAD_S
        return ["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}"]

    def url_for(self, wav_url: str | None) -> str | None:
        """Local cache URL if the clip is already cached, else None.

        Pure lookup (no download), so it cheaply resolves audio for *every*
        record — clips cached on an earlier poll resolve too.
        """
        cid = self.clip_id(wav_url)
        if cid and cid in self._cached:
            return self._clip_url(cid)
        return None

    async def async_fetch(self, wav_url: str | None) -> str | None:
        """Download the clip if needed; return its cache URL (None on failure).

        `wav_url` is a clip reference (normalize.clip_ref). With ffmpeg, the
        silence check, the gain and the stored clip all cover only the
        detection's window, so a louder bird elsewhere in a shared 30 s file
        doesn't set the level, and playback starts at the call.
        """
        cid = self.clip_id(wav_url)
        if not cid:
            return None
        if cid in self._cached:
            return self._clip_url(cid)
        if cid in self._silent:
            return None  # known to have no real signal; don't re-download
        url, offset = self.split_ref(wav_url)
        window = self._window(offset)
        src = self._dir / f"{cid}.src.flac"
        try:
            async with self._session.get(url) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Audio clip fetch HTTP %s", resp.status)
                    return None
                data = await read_capped(resp, MAX_CLIP_DOWNLOAD_BYTES)
            async with aiofiles.open(src, "wb") as f:
                await f.write(data)
        except (aiohttp.ClientError, OSError, DownloadTooLarge) as err:  # OSError covers TimeoutError
            _LOGGER.debug("Could not cache audio clip: %s", err)
            return None
        ext = "flac"
        if self._ffmpeg:
            peak = await self._measure_peak(src, window)
            if peak is not None and peak < AUDIO_SILENCE_FLOOR_DB:
                # No real signal — treat the clip as missing so the card shows no
                # play button (better than a "Playing…" state with no output).
                self._silent.add(cid)
                await self._hass.async_add_executor_job(self._unlink, src)
                return None
            if await self._encode(src, cid, peak, window):
                ext = _AAC_EXT
        await self._hass.async_add_executor_job(self._finish, src, cid, ext)
        self._cached[cid] = ext
        return self._clip_url(cid)

    async def async_convert_legacy(self, pause: float = 0.5) -> int:
        """Re-encode the cache's FLAC clips to AAC, one at a time.

        Older versions stored normalized FLAC, about 6x the size of the AAC that
        replaces it. Run as a background task: clips stay served as FLAC until
        their turn, each keeps its original mtime (so retention ages are
        unchanged), and `pause` spaces the ffmpeg runs out. A clip that fails is
        left as FLAC and ages out as before. Returns how many were converted.
        """
        if not self._ffmpeg:
            return 0
        pending = [cid for cid, ext in self._cached.items() if ext == "flac"]
        converted = 0
        self._converting = True
        try:
            for cid in pending:
                if self._cached.get(cid) == "flac" and await self._convert(cid):
                    converted += 1
                await asyncio.sleep(pause)
        finally:
            self._converting = False
        if converted:
            _LOGGER.debug("Converted %d cached clips to AAC", converted)
        return converted

    async def _convert(self, cid: str) -> bool:
        src = self._dir / f"{cid}.flac"
        try:
            mtime = (await self._hass.async_add_executor_job(src.stat)).st_mtime
        except OSError:
            return False  # pruned meanwhile
        peak = await self._measure_peak(src)
        if peak is None or peak < AUDIO_SILENCE_FLOOR_DB:
            return False  # unreadable, or nothing to hear: leave it to age out
        # An already-normalized clip peaks near the target, so its gain is ~0.
        if not await self._encode(src, cid, peak):
            return False
        dst = self._dir / f"{cid}.{_AAC_EXT}"
        self._cached[cid] = _AAC_EXT
        await self._hass.async_add_executor_job(self._replace_flac, src, dst, mtime)
        return True

    def _replace_flac(self, src: Path, dst: Path, mtime: float) -> None:
        try:
            os.utime(dst, (mtime, mtime))
        except OSError:
            pass
        self._unlink(src)

    async def _encode(
        self, src: Path, cid: str, peak: float | None, window: list[str] | None = None
    ) -> bool:
        """Normalize the raw clip and encode it as AAC to `<cid>.m4a`.

        Detection clips are often very quiet, so faint calls are inaudible at the
        raw level. We apply a *per-file* gain to bring the clip's peak to the
        configured target (self._norm_target, so loud clips aren't blown out),
        capping the boost at AUDIO_NORM_MAX_GAIN_DB so a near-silent clip isn't
        amplified into full-scale noise. `peak` is the clip's measured max_volume
        (dBFS) from async_fetch; without it the clip is encoded as is. `window`
        (from _window) trims the input to the detection; None keeps it all, as
        for older clips, whose offset isn't known. ffmpeg's
        built-in AAC encoder is in every build, unlike libmp3lame or libopus.
        Returns False (leaving no output) if encoding fails.
        """
        gain = 0.0 if peak is None else min(self._norm_target - peak, AUDIO_NORM_MAX_GAIN_DB)
        tmp = self._dir / f"{cid}.tmp.{_AAC_EXT}"
        try:
            code = await self._run_ffmpeg(
                "-y", *(window or []), "-i", str(src), "-af", f"volume={gain:.1f}dB",
                "-c:a", "aac", "-b:a", AUDIO_AAC_BITRATE,
                # moov atom up front, so a browser can start playing at once
                "-movflags", "+faststart",
                str(tmp),
            )
            return await self._hass.async_add_executor_job(
                self._swap, tmp, self._dir / f"{cid}.{_AAC_EXT}", code == 0
            )
        except (OSError, ValueError) as err:
            _LOGGER.debug("Audio encode failed: %s", err)
            await self._hass.async_add_executor_job(self._unlink, tmp)
            return False

    async def _measure_peak(self, path: Path, window: list[str] | None = None) -> float | None:
        """Return the clip's max_volume in dBFS via ffmpeg volumedetect, over
        `window` (from _window) if given, else the whole file. None if ffmpeg
        fails or reports no level."""
        result = await self._ffmpeg_exec(
            *(window or []), "-i", str(path), "-af", "volumedetect", "-f", "null", "-",
            capture_stderr=True,
        )
        if result is None:
            return None
        for line in result[1].decode("utf-8", "replace").splitlines():
            if "max_volume:" in line:
                try:
                    return float(line.split("max_volume:")[1].split("dB")[0])
                except (IndexError, ValueError):
                    return None
        return None

    async def _run_ffmpeg(self, *args: str) -> int | None:
        """Run ffmpeg; its exit code, or None if it couldn't run or timed out."""
        result = await self._ffmpeg_exec(*args)
        return None if result is None else result[0]

    async def _ffmpeg_exec(
        self, *args: str, capture_stderr: bool = False
    ) -> tuple[int | None, bytes] | None:
        """Run ffmpeg with `args`, returning (exit code, stderr).

        None if it can't start (the binary went away since setup) or runs
        past AUDIO_FFMPEG_TIMEOUT_S, in which case it's killed. stderr is
        captured only when asked for, and is b"" otherwise.
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                self._ffmpeg, "-hide_banner", "-nostdin", *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE if capture_stderr else asyncio.subprocess.DEVNULL,
            )
        except OSError as err:
            _LOGGER.debug("Could not run ffmpeg: %s", err)
            return None
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), AUDIO_FFMPEG_TIMEOUT_S)
        except TimeoutError:
            _LOGGER.debug("ffmpeg ran past %s s, killing it", AUDIO_FFMPEG_TIMEOUT_S)
            proc.kill()
            await proc.wait()
            return None
        return proc.returncode, stderr or b""

    @staticmethod
    def _swap(tmp: Path, path: Path, ok: bool) -> bool:
        """Move a finished encode into place, or drop it. True if it's in place."""
        try:
            if ok and tmp.exists() and tmp.stat().st_size > 0:
                os.replace(tmp, path)
                return True
        except OSError:
            pass
        try:
            tmp.unlink()
        except OSError:
            pass
        return False

    def _finish(self, src: Path, cid: str, ext: str) -> None:
        """Drop the raw download once encoded, or keep it as the clip."""
        if ext == _AAC_EXT:
            self._unlink(src)
        else:
            os.replace(src, self._dir / f"{cid}.flac")

    async def async_prune(self, max_age_days: int, max_bytes: int) -> None:
        """Delete clips older than max_age_days, then the oldest until the
        cache fits in max_bytes (once any FLAC conversion has finished).

        The files are deleted on a worker thread, and the index is updated
        back here on the event loop, where async_convert_legacy reads it.
        """
        cap = None if self._converting else max_bytes
        removed = await self._hass.async_add_executor_job(self._prune, max_age_days, cap)
        for p in removed:
            if self._cached.get(p.stem) == p.suffix[1:]:
                del self._cached[p.stem]

    def _prune(self, max_age_days: int, max_bytes: int | None) -> list[Path]:
        """Delete the files async_prune describes; return the ones deleted."""
        cutoff = time.time() - max_age_days * 86400
        removed: list[Path] = []
        kept: list[tuple[float, int, Path]] = []
        for p in self._clip_files():
            if "." in p.stem:
                continue  # in flight (see _index)
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff:
                if self._unlink(p):
                    removed.append(p)
            else:
                kept.append((st.st_mtime, st.st_size, p))
        if max_bytes is None:
            return removed
        total = sum(size for _, size, _ in kept)
        kept.sort()  # oldest first
        for _, size, p in kept:
            if total <= max_bytes:
                break
            if self._unlink(p):
                removed.append(p)
            total -= size
        return removed

    @staticmethod
    def _unlink(p: Path) -> bool:
        """Delete a file, ignoring errors. Whether it was deleted.

        Runs on a worker thread, so it leaves the index alone; see async_prune.
        """
        try:
            p.unlink()
        except OSError:
            return False
        return True
